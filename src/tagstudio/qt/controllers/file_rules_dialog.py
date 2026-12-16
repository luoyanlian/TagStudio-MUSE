# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from dataclasses import replace
from pathlib import Path, PureWindowsPath

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from tagstudio.core.library.management import (
    FileRules,
    normalize_folder,
    normalize_suffix,
    restore_default_blacklist,
)
from tagstudio.core.utils.types import unwrap
from tagstudio.i18n.translations import Translations
from tagstudio.qt.theme_widgets import RibbonHeading, SakuraTrim, StationeryPanel
from tagstudio.qt.themes import sakura_style, shoujo_enabled


class FileRulesDialog(QDialog):
    """Edit a draft. The caller persists it after acceptance."""

    def __init__(self, parent, root: Path, rules: FileRules, *, management_dir: Path | None = None):
        super().__init__(parent)
        self.setProperty("themeOwnTitle", "true")
        self.root = root
        self.management_dir = management_dir
        self.initial = rules
        self.draft = rules
        self._rule_panels: list[tuple[QGroupBox, RibbonHeading, str]] = []
        self.setWindowTitle(Translations["management.rules"])
        self.resize(740, 490)
        layout = QVBoxLayout(self)
        panels = QHBoxLayout()
        layout.addLayout(panels, 1)
        self._build_panel(panels, "black")
        self._build_panel(panels, "white")
        buttons = self._buttons = QHBoxLayout()
        buttons.addWidget(SakuraTrim(), 1)
        buttons.addStretch()
        save = QPushButton(Translations["management.save"])
        save.setAutoDefault(False)
        save.setProperty("themeRole", "pink")
        save.setProperty("themePrimary", "true")
        save.clicked.connect(self._save)
        back = QPushButton(Translations["management.back"])
        back.setAutoDefault(False)
        back.clicked.connect(self.reject)
        buttons.addWidget(save)
        buttons.addWidget(back)
        layout.addLayout(buttons)
        self.refresh_interface_theme()

    def _build_panel(self, panels: QHBoxLayout, mode):
        title = Translations[f"management.{mode}"]
        frame: QFrame = StationeryPanel()
        frame.setProperty("themeRulesPanel", "true")
        panels.addWidget(frame, 1)
        panel_layout = QVBoxLayout(frame)
        panel_layout.setContentsMargins(6, 6, 6, 9)
        heading = RibbonHeading(title, lavender=mode == "white")
        panel_layout.addWidget(heading)
        panel = QGroupBox(title)
        panel.setObjectName("shoujoRuleBody")
        panel_layout.addWidget(panel, 1)
        self._rule_panels.append((panel, heading, title))
        layout = QVBoxLayout(panel)
        enabled = QCheckBox(Translations["management.enabled"])
        enabled.setObjectName(mode + "_enabled")
        enabled.setChecked(self.draft.mode == mode)
        enabled.clicked.connect(lambda checked: self._set_mode(mode if checked else "off"))
        if mode == "black":
            controls = QHBoxLayout()
            controls.addWidget(enabled)
            controls.addStretch()
            reset = QPushButton(Translations["management.reset_blacklist"])
            reset.setObjectName("black_reset")
            reset.setAutoDefault(False)
            reset.clicked.connect(self._reset_blacklist)
            controls.addWidget(reset)
            layout.addLayout(controls)
        else:
            layout.addWidget(enabled)
        self._rule_list(layout, mode + "_suffixes", "suffix")
        self._rule_list(layout, mode + "_folders", "folder")
        if mode == "black" and self.draft.legacy_patterns:
            warning = QLabel(Translations["management.legacy"])
            warning.setWordWrap(True)
            layout.addWidget(warning)
            self._rule_list(layout, "legacy_patterns", None)
        layout.addStretch()

    def refresh_interface_theme(self) -> None:
        active = shoujo_enabled()
        self._buttons.setStretch(1, 0 if sakura_style() else 1)
        for panel, heading, title in self._rule_panels:
            panel.setTitle("" if active else title)
            heading.setVisible(active)
            unwrap(panel.layout()).setContentsMargins(*((5, 4, 5, 5) if active else (9, 9, 9, 9)))

    def _set_mode(self, mode):
        self.draft = replace(self.draft, mode=mode)
        for name in ("black", "white"):
            unwrap(self.findChild(QCheckBox, name + "_enabled")).setChecked(name == mode)

    def _rule_list(self, layout: QVBoxLayout, field: str, kind: str | None):
        entries = QListWidget()
        entries.setObjectName(field)
        entries.addItems(getattr(self.draft, field))
        if kind is not None:
            row = QHBoxLayout()
            text = QLineEdit()
            text.setObjectName(field + "_input")
            text.setPlaceholderText(Translations[f"management.{kind}"])
            row.addWidget(text, 1)
            if kind == "folder":
                browse = QPushButton(Translations["management.browse"])
                browse.setObjectName(field + "_browse")
                browse.setAutoDefault(False)
                browse.setProperty("themePrimary", "true")
                browse.clicked.connect(lambda: self._browse(entries, field, text))
                row.addWidget(browse)
            add = QPushButton(Translations["management.add"])
            add.setObjectName(field + "_add")
            add.setAutoDefault(False)
            add.clicked.connect(lambda: self._add(entries, field, kind, text))
            text.returnPressed.connect(add.click)
            row.addWidget(add)
            layout.addLayout(row)
            if kind == "folder":
                edit = QPushButton(Translations["management.replace_folder"])
                edit.setObjectName(field + "_replace")
                edit.setAutoDefault(False)
                edit.setEnabled(False)
                entries.currentTextChanged.connect(text.setText)
                entries.currentRowChanged.connect(lambda index: edit.setEnabled(index >= 0))
                edit.clicked.connect(
                    lambda: self._add(entries, field, kind, text, replace_row=True)
                )
                layout.addWidget(edit)
        layout.addWidget(entries)
        remove = QPushButton(Translations["management.remove"])
        remove.setObjectName(field + "_remove")
        remove.setAutoDefault(False)
        remove.clicked.connect(lambda: self._remove(entries, field))
        layout.addWidget(remove)

    def _browse(self, entries: QListWidget, field: str, text: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(
            self, Translations["management.folder"], str(self.root), QFileDialog.Option.ShowDirsOnly
        )
        if path:
            text.setText(path)
            self._add(entries, field, "folder", text)

    def _add(
        self,
        entries: QListWidget,
        field: str,
        kind: str,
        text: QLineEdit,
        *,
        replace_row: bool = False,
    ):
        try:
            value = (
                normalize_folder(self.root, text.text(), management_dir=self.management_dir)
                if kind == "folder"
                else normalize_suffix(text.text())
            )
        except ValueError, OSError, RuntimeError:
            QMessageBox.warning(
                self, self.windowTitle(), Translations[f"management.invalid_{kind}"]
            )
            return
        values = getattr(self.draft, field)
        index = entries.currentRow() if replace_row else -1
        normalize = PureWindowsPath if kind == "folder" else str.casefold
        key = normalize(value)
        if any(normalize(item) == key for row, item in enumerate(values) if row != index):
            QMessageBox.warning(
                self, self.windowTitle(), Translations[f"management.duplicate_{kind}"]
            )
            return
        if index >= 0:
            self.draft = replace(
                self.draft, **{field: (*values[:index], value, *values[index + 1 :])}
            )
            entries.item(index).setText(value)
        else:
            self.draft = replace(self.draft, **{field: (*values, value)})
            entries.addItem(value)
        text.clear()

    def _remove(self, entries: QListWidget, field: str):
        index = entries.currentRow()
        if index >= 0:
            entries.takeItem(index)
            values = getattr(self.draft, field)
            self.draft = replace(self.draft, **{field: values[:index] + values[index + 1 :]})
            if field == "black_suffixes":
                self.draft = replace(
                    self.draft,
                    legacy_suffixes=tuple(
                        x for x in self.draft.legacy_suffixes if x != values[index]
                    ),
                )

    def _reset_blacklist(self) -> None:
        defaults = restore_default_blacklist(self.draft)
        if defaults == self.draft or not confirm(
            self, Translations["management.reset_blacklist_question"]
        ):
            return
        self.draft = defaults
        for field in ("black_suffixes", "black_folders", "legacy_patterns"):
            entries = self.findChild(QListWidget, field)
            if entries is not None:
                entries.clear()
                entries.addItems(getattr(defaults, field))
            editor = self.findChild(QLineEdit, field + "_input")
            if editor is not None:
                editor.clear()

    def _save(self):
        if self.draft.empty_enabled and not confirm(self, Translations["management.empty"]):
            return
        self.accept()

    def reject(self):
        if self.draft == self.initial:
            super().reject()
            return
        box = QMessageBox(self)
        box.setWindowTitle(self.windowTitle())
        box.setText(Translations["management.unsaved"])
        save = box.addButton(Translations["management.save"], QMessageBox.ButtonRole.AcceptRole)
        discard = box.addButton(
            Translations["management.discard"], QMessageBox.ButtonRole.DestructiveRole
        )
        cancel = box.addButton(Translations["management.cancel"], QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() == save:
            self._save()
        elif box.clickedButton() == discard:
            super().reject()


def confirm(parent, message: str, accept_key: str = "management.confirm") -> bool:
    box = QMessageBox(parent)
    box.setWindowTitle(Translations["management.title"])
    box.setText(message)
    accept = box.addButton(Translations[accept_key], QMessageBox.ButtonRole.AcceptRole)
    cancel_key = (
        "management.later" if accept_key == "management.manage_now" else "management.cancel"
    )
    cancel = box.addButton(Translations[cancel_key], QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() == accept
