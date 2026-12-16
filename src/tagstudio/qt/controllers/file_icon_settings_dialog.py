# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections import Counter
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import override

from PIL import Image, ImageQt
from PySide6.QtCore import QSignalBlocker, QSize, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.file_icon_rules import (
    DEFAULT_CATEGORIES,
    IconCategory,
    effective_categories,
    normalize_suffix,
)
from tagstudio.i18n.translations import Translations
from tagstudio.qt.controllers.cover_crop_dialog import CoverCropDialog
from tagstudio.qt.file_icon_settings import (
    MAX_FILE_ICON_BYTES,
    FileIconSettings,
    FileIconStore,
    decode_file_icon,
)
from tagstudio.qt.theme_widgets import RibbonHeading, SakuraTrim, StationeryPanel
from tagstudio.qt.themes import shoujo_enabled
from tagstudio.qt.window_sizing import fit_header_text

IconPreview = Callable[[str, FileIconSettings, dict[str, bytes]], QPixmap]
_SAMPLES = ("a.txt", "a.png", "a.mp4", "a.tar.gz", "a.blend", "a.exe", "README")
_USER_ROLE = Qt.ItemDataRole.UserRole
_THUMB_EDGE = 46


def _text(key: str) -> str:
    return Translations[f"file_icons.{key}"]


def _category_name(category: IconCategory) -> str:
    return _text(f"category.{category.value}")


def _small_icon(payload: bytes | None) -> QIcon:
    if payload is None:
        return QIcon()
    try:
        image = decode_file_icon(payload)
        edge = _THUMB_EDGE * 2
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        return QIcon(QPixmap.fromImage(ImageQt.ImageQt(image)))
    except ValueError:
        return QIcon()


class FileIconSettingsDialog(QDialog):
    """Edit file icon rules locally and publish only a committed configuration."""

    def __init__(
        self,
        parent: QWidget | None,
        store: FileIconStore,
        settings: FileIconSettings,
        *,
        preview: IconPreview,
        styles: Mapping[str, str],
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(_text("title"))
        available = self.screen().availableGeometry()
        self.resize(min(765, available.width() - 32), min(670, available.height() - 48))
        self.settings = settings
        self._draft = deepcopy(settings)
        if self._draft.style not in styles:
            self._draft.style = "default"
        self._store = store
        self._preview = preview
        self._pending: dict[str, bytes] = {}
        self._sections: list[tuple[QGroupBox, str]] = []
        self._previews: list[tuple[str, QLabel]] = []

        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        body = QVBoxLayout(content)
        choices = QHBoxLayout()
        body.addLayout(choices)
        self._build_style_controls(choices, styles)
        self._build_preview(body)
        tabs = QTabWidget()
        tabs.addTab(self._build_rules(), _text("categories"))
        tabs.addTab(self._build_custom_icons(), _text("custom"))
        body.addWidget(tabs, 1)

        self._warning = QLabel(Translations[store.warning] if store.warning else "")
        self._warning.setWordWrap(True)
        self._warning.setVisible(bool(store.warning))
        layout.addWidget(self._warning)
        self._save_error = QLabel()
        self._save_error.setObjectName("fileIconSaveError")
        self._save_error.setWordWrap(True)
        self._save_error.hide()
        layout.addWidget(self._save_error)

        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(SakuraTrim(), 1)
        buttons.addStretch(1)
        save = self._button(Translations["management.save"], "fileIconSave", self.accept)
        save.setProperty("themeRole", "pink")
        buttons.addWidget(save)
        buttons.addWidget(
            self._button(Translations["management.back"], "fileIconBack", self.reject)
        )

        self.refresh_interface_theme()
        self._refresh_rules()
        self._refresh_custom_icons()

    @staticmethod
    def _button(label: str, name: str, action: Callable[[], None]) -> QPushButton:
        button = QPushButton(label)
        button.setObjectName(name)
        button.setAutoDefault(False)
        button.clicked.connect(action)
        return button

    def _section(self, key: str, *, lavender: bool = False) -> tuple[QWidget, QVBoxLayout]:
        title = _text(key)
        frame = StationeryPanel(corner_flower=False)
        frame.setProperty("themeRulesPanel", "true")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(7, 6, 7, 8)
        heading = RibbonHeading(title, lavender=lavender)
        # The ribbon paints a single line. A wrapping size hint forces the scroll area to use
        # the lists' preferred height even when they can shrink to fit the dialog.
        heading.setWordWrap(False)
        layout.addWidget(heading)
        group = QGroupBox(title)
        group.setObjectName("shoujoRuleBody")
        self._sections.append((group, title))
        layout.addWidget(group)
        return frame, QVBoxLayout(group)

    def refresh_interface_theme(self) -> None:
        themed = shoujo_enabled()
        for group, title in self._sections:
            group.setTitle("" if themed else title)
            if (layout := group.layout()) is not None:
                layout.setContentsMargins(5, 5, 5, 5)

    def _build_style_controls(self, choices: QHBoxLayout, styles: Mapping[str, str]) -> None:
        style_frame, style_layout = self._section("style")
        self._style = QComboBox()
        self._style.setObjectName("fileIconStyle")
        self._style.setAccessibleName(_text("style"))
        for identifier, label in styles.items():
            self._style.addItem(Translations[label], identifier)
        style = self._style.findData(self._draft.style)
        self._style.setCurrentIndex(style if style >= 0 else self._style.findData("default"))
        self._style.currentIndexChanged.connect(self._style_changed)
        style_layout.addWidget(self._style)
        choices.addWidget(style_frame, 1)

        automatic_frame, automatic_layout = self._section("automatic", lavender=True)
        self._automatic = QComboBox()
        self._automatic.setObjectName("fileIconAutomatic")
        self._automatic.setAccessibleName(_text("automatic"))
        self._automatic.addItem(_text("off"), userData=False)
        self._automatic.addItem(_text("on"), userData=True)
        self._automatic.setCurrentIndex(int(self._draft.automatic_thumbnails))
        self._automatic.currentIndexChanged.connect(self._automatic_changed)
        automatic_layout.addWidget(self._automatic)
        choices.addWidget(automatic_frame, 1)

    def _build_preview(self, body: QVBoxLayout) -> None:
        panel = QGroupBox(_text("preview"))
        preview_row = QHBoxLayout(panel)
        for filename in _SAMPLES:
            column = QVBoxLayout()
            image = QLabel()
            image.setFixedHeight(60)
            image.setAlignment(Qt.AlignmentFlag.AlignCenter)
            image.setAccessibleName(filename)
            image.setToolTip(filename)
            column.addWidget(image)
            filename_label = QLabel(filename)
            filename_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(filename_label)
            self._previews.append((filename, image))
            preview_row.addLayout(column, 1)
        body.addWidget(panel)

    @staticmethod
    def _tree(*columns: str) -> QTreeWidget:
        tree = QTreeWidget()
        tree.setHeaderLabels(list(columns))
        tree.setRootIsDecorated(False)
        tree.setItemsExpandable(False)
        tree.setAlternatingRowColors(True)
        tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        header = tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, max(120, tree.fontMetrics().horizontalAdvance(columns[0]) + 28))
        tree.setSortingEnabled(True)
        tree.sortItems(0, Qt.SortOrder.AscendingOrder)
        fit_header_text(header)
        return tree

    def _build_rules(self) -> QWidget:
        frame, layout = self._section("categories")
        filters = QHBoxLayout()
        self._search = QLineEdit()
        self._search.setPlaceholderText(_text("search_suffix"))
        self._search.setAccessibleName(_text("search_suffix"))
        self._filter = QComboBox()
        self._filter.setAccessibleName(_text("category"))
        filters.addWidget(self._search, 1)
        filters.addWidget(self._filter)
        layout.addLayout(filters)

        self._rules = self._tree(_text("suffix"), _text("category"))
        self._rules.setObjectName("fileIconRules")
        self._rules.setUniformRowHeights(True)
        self._rules.currentItemChanged.connect(self._select_rule)
        self._search.textChanged.connect(lambda _text: self._populate_rules())
        self._filter.currentIndexChanged.connect(lambda _index: self._populate_rules())

        edit = QHBoxLayout()
        self._suffix = QLineEdit()
        self._suffix.setObjectName("fileIconRuleSuffix")
        self._suffix.setPlaceholderText(Translations["management.suffix"])
        self._suffix.setAccessibleName(_text("suffix"))
        self._target = QComboBox()
        self._target.setObjectName("fileIconRuleCategory")
        self._target.setAccessibleName(_text("category"))
        for category in IconCategory:
            self._target.addItem(_category_name(category), category)
        edit.addWidget(self._suffix, 1)
        self._target.setMinimumHeight(self._target.sizeHint().height())
        edit.addWidget(self._target)
        edit.addWidget(
            self._button(_text("apply_category"), "fileIconApplyCategory", self._apply_category)
        )
        self._suffix.returnPressed.connect(self._apply_category)
        layout.addLayout(edit)

        actions = QHBoxLayout()
        self._remove_rule = self._button(
            _text("delete_rule"), "fileIconDeleteRule", self._delete_rule
        )
        self._remove_rule.setEnabled(False)
        actions.addWidget(self._remove_rule)
        actions.addStretch()
        self._reset = self._button(
            _text("reset_categories"), "fileIconResetCategories", self._reset_categories
        )
        actions.addWidget(self._reset)
        layout.addLayout(actions)
        layout.addWidget(self._rules, 1)
        return frame

    def _build_custom_icons(self) -> QWidget:
        frame, layout = self._section("custom", lavender=True)
        edit = QHBoxLayout()
        self._custom_suffix = QLineEdit()
        self._custom_suffix.setPlaceholderText(Translations["management.suffix"])
        self._custom_suffix.setAccessibleName(_text("suffix"))
        self._custom_suffix.setObjectName("fileIconCustomSuffix")
        self._custom_suffix.returnPressed.connect(self._choose_custom_icon)
        edit.addWidget(self._custom_suffix, 1)
        edit.addWidget(
            self._button(_text("choose_icon"), "fileIconChooseCustom", self._choose_custom_icon)
        )
        layout.addLayout(edit)
        self._icons = self._tree(_text("suffix"), _text("preview"), _text("actions"))
        self._icons.setObjectName("fileIconCustomList")
        self._icons.setIconSize(QSize(_THUMB_EDGE, _THUMB_EDGE))
        header = self._icons.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self._icons, 1)
        return frame

    def _style_changed(self) -> None:
        self._draft.style = self._style.currentData()
        self._update_preview()

    def _automatic_changed(self) -> None:
        self._draft.automatic_thumbnails = bool(self._automatic.currentData())
        self._update_preview()

    def _update_preview(self) -> None:
        for filename, label in self._previews:
            label.setPixmap(self._preview(filename, self._draft, self._pending))

    def _refresh_rules(self, selected: str = "") -> None:
        counts = Counter(effective_categories(self._draft.overrides).values())
        current = self._filter.currentData()
        with QSignalBlocker(self._filter):
            self._filter.clear()
            self._filter.addItem(_text("all_categories"), None)
            for category in IconCategory:
                label = Translations.format(
                    "file_icons.category_count",
                    category=_category_name(category),
                    count=counts[category],
                )
                self._filter.addItem(label, category)
            self._filter.setCurrentIndex(max(0, self._filter.findData(current)))
        self._reset.setEnabled(bool(self._draft.overrides))
        self._populate_rules(selected)
        self._update_preview()

    def _populate_rules(self, selected: str = "") -> None:
        self._rules.clear()
        active_filter = self._filter.currentData()
        search = self._search.text().strip().lstrip(".").casefold()
        for suffix, category in effective_categories(self._draft.overrides).items():
            if (active_filter is not None and category != active_filter) or search not in suffix:
                continue
            item = QTreeWidgetItem([suffix, _category_name(category)])
            item.setToolTip(0, suffix)
            item.setData(0, _USER_ROLE, suffix)
            item.setData(1, _USER_ROLE, category)
            if suffix in self._draft.overrides and self._draft.overrides[suffix] is None:
                item.setText(1, f"{_category_name(category)} · {_text('category_removed')}")
                item.setToolTip(1, _text("category_removed"))
            self._rules.addTopLevelItem(item)
            if selected == suffix:
                self._rules.setCurrentItem(item)

    def _select_rule(self, item: QTreeWidgetItem | None) -> None:
        self._remove_rule.setEnabled(
            item is not None
            and (suffix := item.data(0, _USER_ROLE)) is not None
            and (suffix not in self._draft.overrides or self._draft.overrides[suffix] is not None)
        )
        if item is not None:
            self._suffix.setText(item.data(0, _USER_ROLE))
            self._target.setCurrentIndex(self._target.findData(item.data(1, _USER_ROLE)))

    def _read_suffix(self, text: str) -> str | None:
        try:
            return normalize_suffix(text)
        except ValueError:
            QMessageBox.warning(self, self.windowTitle(), Translations["management.invalid_suffix"])
            return None

    def _apply_category(self) -> None:
        suffix = self._read_suffix(self._suffix.text())
        if suffix is None:
            return
        category = IconCategory(self._target.currentData())
        old = effective_categories(self._draft.overrides).get(suffix)
        removed = suffix in self._draft.overrides and self._draft.overrides[suffix] is None
        if old == category and not removed:
            text = Translations.format(
                "file_icons.category_duplicate", suffix=suffix, category=_category_name(category)
            )
            QMessageBox.information(self, self.windowTitle(), text)
            return
        if old is not None and old != category:
            text = Translations.format(
                "file_icons.category_conflict",
                suffix=suffix,
                current=_category_name(old),
                target=_category_name(category),
            )
            if not self._confirm(text):
                return
        self._draft.overrides[suffix] = category
        self._refresh_rules(suffix)

    def _delete_rule(self) -> None:
        if (item := self._rules.currentItem()) is None:
            return
        suffix = item.data(0, _USER_ROLE)
        if suffix in DEFAULT_CATEGORIES:
            self._draft.overrides[suffix] = None
        else:
            self._draft.overrides.pop(suffix, None)
        self._refresh_rules(suffix)

    def _reset_categories(self) -> None:
        if self._confirm(_text("reset_confirmation")):
            self._draft.overrides.clear()
            self._refresh_rules()

    def _payload(self, suffix: str) -> bytes | None:
        if suffix in self._pending:
            return self._pending[suffix]
        resource_id = self._draft.custom_icons[suffix]
        try:
            if (path := self._store.resolve_icon(resource_id)) is not None:
                with path.open("rb") as source:
                    return source.read(MAX_FILE_ICON_BYTES + 1)
        except OSError:
            pass
        return None

    def _refresh_custom_icons(self) -> None:
        self._icons.clear()
        for suffix in sorted(self._draft.custom_icons.keys() | self._pending.keys()):
            item = QTreeWidgetItem([suffix])
            item.setToolTip(0, suffix)
            item.setSizeHint(1, QSize(_THUMB_EDGE + 7, _THUMB_EDGE + 7))
            icon = _small_icon(self._payload(suffix))
            if icon.isNull():
                item.setText(1, _text("invalid_resource"))
                item.setToolTip(1, _text("invalid_resource"))
            else:
                item.setIcon(1, icon)
            self._icons.addTopLevelItem(item)
            actions = QWidget()
            row = QHBoxLayout(actions)
            row.setContentsMargins(3, 3, 3, 3)
            row.addWidget(
                self._button(
                    _text("replace_icon"),
                    f"fileIconReplace.{suffix}",
                    lambda value=suffix: self._pick_image(value),
                )
            )
            row.addWidget(
                self._button(
                    _text("delete_icon"),
                    f"fileIconDelete.{suffix}",
                    lambda value=suffix: self._delete_icon(value),
                )
            )
            self._icons.setItemWidget(item, 2, actions)

    def _choose_custom_icon(self) -> None:
        suffix = self._read_suffix(self._custom_suffix.text())
        if suffix is not None:
            self._pick_image(suffix)

    def _pick_image(self, suffix: str) -> None:
        filename, _ = QFileDialog.getOpenFileName(
            self, _text("custom"), "", Translations["cover.image_filter"]
        )
        if not filename:
            return
        crop = CoverCropDialog(Path(filename), self, suffix_icon=True)
        if crop.exec() == QDialog.DialogCode.Accepted and crop.payload is not None:
            self._pending[suffix] = crop.payload
            self._custom_suffix.clear()
            self._refresh_custom_icons()
            self._update_preview()
        crop.deleteLater()

    def _delete_icon(self, suffix: str) -> None:
        if self._confirm(Translations.format("file_icons.delete_confirmation", suffix=suffix)):
            self._pending.pop(suffix, None)
            self._draft.custom_icons.pop(suffix, None)
            self._refresh_custom_icons()
            self._update_preview()

    def _confirm(self, message: str) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle(self.windowTitle())
        box.setText(message)
        confirm = box.addButton(
            Translations["management.confirm"], QMessageBox.ButtonRole.AcceptRole
        )
        cancel = box.addButton(Translations["management.cancel"], QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() == confirm

    @override
    def accept(self) -> None:
        recover = bool(self._store.warning)
        if recover and not self._confirm(_text("recover_confirmation")):
            return
        if recover or self._draft != self.settings or self._pending:
            try:
                self.settings = self._store.save(self._draft, self._pending, recover=recover)
            except (OSError, ValueError) as error:
                self._save_error.setText(Translations.format("management.save_error", error=error))
                self._save_error.show()
                return
        self._pending.clear()
        super().accept()

    @override
    def reject(self) -> None:
        if self._draft != self.settings or self._pending:
            box = QMessageBox(self)
            box.setWindowTitle(self.windowTitle())
            box.setText(_text("unsaved"))
            save = box.addButton(Translations["management.save"], QMessageBox.ButtonRole.AcceptRole)
            discard = box.addButton(
                Translations["management.discard"], QMessageBox.ButtonRole.DestructiveRole
            )
            cancel = box.addButton(
                Translations["management.cancel"], QMessageBox.ButtonRole.RejectRole
            )
            box.setDefaultButton(cancel)
            box.exec()
            if box.clickedButton() == save:
                self.accept()
                return
            if box.clickedButton() != discard:
                return
        self._pending.clear()
        self._draft = deepcopy(self.settings)
        super().reject()
