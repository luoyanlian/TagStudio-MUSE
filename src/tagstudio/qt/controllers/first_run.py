# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from dataclasses import replace
from pathlib import Path
from typing import override

import structlog
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.enums import Theme
from tagstudio.core.library.alchemy.library import Library
from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import AppearanceSettings, AppSettings, InterfaceTheme
from tagstudio.qt.appearance import add_font_rows, color_mode_selector, valid_appearance_color
from tagstudio.qt.file_icon_renderer import FILE_ICON_STYLES, FileIconRenderer
from tagstudio.qt.file_icon_settings import FileIconSettings, FileIconStore
from tagstudio.qt.mixed.settings_panel import FunctionSettings
from tagstudio.qt.qt_file_renderer import QtFileRenderer
from tagstudio.qt.themes import ThemeController

logger = structlog.get_logger(__name__)


class FirstRunDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        settings: AppSettings,
        icon_store: FileIconStore,
        icons: FileIconSettings,
        themes: ThemeController,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.icon_settings = icons
        self._icon_store = icon_store
        self._themes = themes
        self._renderer = QtFileRenderer(Library(), settings, FileIconRenderer(icon_store))
        self.setWindowTitle(Translations["setup.title"])
        self.setObjectName("firstRunPersonalization")

        root = QVBoxLayout(self)
        intro = QLabel(Translations["setup.description"], self)
        intro.setWordWrap(True)
        root.addWidget(intro)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        page = QWidget(scroll)
        page.setObjectName("personalizationPage")
        grid = QGridLayout(page)
        grid.setContentsMargins(4, 4, 4, 4)
        grid.setSpacing(10)

        features = QGroupBox(Translations["settings.function"], page)
        self.functions = FunctionSettings(settings, features)
        feature_layout = QVBoxLayout(features)
        feature_layout.addWidget(self.functions)
        feature_layout.addStretch()

        icons_group = QGroupBox(Translations["file_icons.style"], page)
        icon_layout = QFormLayout(icons_group)
        icon_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.icon_style = QComboBox(icons_group)
        self.icon_style.setObjectName("fileIconStyle")
        for identifier, label in FILE_ICON_STYLES.items():
            self.icon_style.addItem(Translations[label], identifier)
        index = self.icon_style.findData(icons.style)
        self.icon_style.setCurrentIndex(
            index if index >= 0 else self.icon_style.findData("default")
        )
        icon_layout.addRow(Translations["file_icons.style"], self.icon_style)
        self.auto_thumbnails = QCheckBox(Translations["file_icons.automatic"], icons_group)
        self.auto_thumbnails.setChecked(icons.automatic_thumbnails)
        icon_layout.addRow(self.auto_thumbnails)
        icon_samples = QHBoxLayout()
        self._samples = {}
        for filename in ("sample.txt", "sample.jpg", "sample.zip"):
            sample = QLabel(icons_group)
            sample.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sample.setAccessibleName(Path(filename).suffix)
            icon_samples.addWidget(sample)
            self._samples[filename] = sample
        icon_layout.addRow(icon_samples)

        font_group = QGroupBox(Translations["setup.font"], page)
        font_layout = QFormLayout(font_group)
        font_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.font_family, self.font_color, self.font_points = add_font_rows(font_group, font_layout)
        original = settings.appearance
        index = self.font_family.findData(original.font_family)
        if index < 0:
            self.font_family.addItem(original.font_family, original.font_family)
            index = self.font_family.count() - 1
        self.font_family.setCurrentIndex(index)
        self.font_color.setText(original.font_color)
        self.font_points.setCurrentIndex(self.font_points.findData(original.font_points))

        themes_group = QGroupBox(Translations["theme.menu"], page)
        theme_layout = QFormLayout(themes_group)
        theme_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.theme_selector = QComboBox(themes_group)
        for theme in InterfaceTheme:
            self.theme_selector.addItem(Translations[f"theme.{theme.value}"], str(theme))
        self.theme_selector.setCurrentIndex(
            self.theme_selector.findData(str(settings.interface_theme))
        )
        theme_layout.addRow(Translations["theme.menu"], self.theme_selector)
        self.color_mode = color_mode_selector(themes_group, settings.theme)
        theme_layout.addRow(Translations["appearance.color_mode"], self.color_mode)
        color_hint = QLabel(Translations["appearance.color_mode_hint"], themes_group)
        color_hint.setWordWrap(True)
        theme_layout.addRow(color_hint)

        width = self.screen().availableGeometry().width()
        available_height = self.screen().availableGeometry().height()
        if width >= 960:
            grid.addWidget(features, 0, 0, 3, 1)
            grid.addWidget(icons_group, 0, 1)
            grid.addWidget(font_group, 1, 1)
            grid.addWidget(themes_group, 2, 1)
            grid.setColumnStretch(0, 6)
            grid.setColumnStretch(1, 5)
        else:
            for row, section in enumerate((features, icons_group, font_group, themes_group)):
                grid.addWidget(section, row, 0)
        grid.setRowStretch(grid.rowCount(), 1)
        scroll.setWidget(page)
        root.addWidget(scroll, 1)

        buttons = QHBoxLayout()
        buttons.addStretch()
        skip = QPushButton(Translations["setup.skip"], self)
        skip.setObjectName("skipPersonalization")
        skip.clicked.connect(self._skip)
        done = QPushButton(Translations["setup.finish"], self)
        done.setObjectName("savePersonalization")
        done.setDefault(True)
        done.clicked.connect(self.accept)
        buttons.addWidget(skip)
        buttons.addWidget(done)
        root.addLayout(buttons)
        self.resize(min(1000, width - 36), min(540 if width >= 960 else 660, available_height - 60))
        self.theme_selector.currentIndexChanged.connect(self._preview_theme)
        self.color_mode.currentIndexChanged.connect(self._preview_theme)
        self.icon_style.currentIndexChanged.connect(self._preview_icons)
        self.font_family.currentIndexChanged.connect(self._preview_font)
        self.font_points.currentIndexChanged.connect(self._preview_font)
        self.font_color.editingFinished.connect(self._preview_font)
        self._preview_theme()

    def _appearance(self) -> AppearanceSettings:
        return self.settings.appearance.model_copy(
            update={
                "font_family": self.font_family.currentData(),
                "font_points": self.font_points.currentData(),
                "font_color": self.font_color.text(),
            }
        )

    def _preview_font(self) -> None:
        appearance = self._appearance()
        if valid_appearance_color(appearance.font_color):
            self._themes.apply_typography(appearance)
            self._refresh_preview_palette()

    def _color_mode(self) -> Theme:
        value = self.color_mode.currentData()
        return Theme.SYSTEM if value is None else Theme(value)

    def _preview_theme(self) -> None:
        theme = InterfaceTheme(self.theme_selector.currentData())
        self.color_mode.setEnabled(theme is InterfaceTheme.CLASSIC)
        appearance = self._appearance()
        if not valid_appearance_color(appearance.font_color):
            appearance.font_color = self.settings.appearance.font_color
        self._themes.apply(theme, appearance, classic_mode=self._color_mode())
        self._refresh_preview_palette()
        self._preview_icons()

    def _refresh_preview_palette(self) -> None:
        # Existing Qt controls can retain their palette when a theme stylesheet is removed.
        palette = QApplication.palette()
        self.setPalette(palette)
        for widget in self.findChildren(QWidget):
            widget.setPalette(palette)

    def _preview_icons(self) -> None:
        icons = replace(self.icon_settings, style=self.icon_style.currentData())
        for filename, sample in self._samples.items():
            sample.setPixmap(
                self._renderer.fallback(
                    Path(filename), (40, 40), self.devicePixelRatioF(), icons, sample=True
                ).pixmap
            )

    def _skip(self) -> None:
        self._save(
            self.settings.model_copy(update={"first_run_configured": True}), self.icon_settings
        )

    @override
    def accept(self) -> None:
        appearance = self._appearance()
        if not valid_appearance_color(appearance.font_color):
            QMessageBox.warning(self, self.windowTitle(), Translations["appearance.bad_color"])
            return
        draft = self.settings.model_copy(
            update={
                **self.functions.values(),
                "interface_theme": InterfaceTheme(self.theme_selector.currentData()),
                "theme": self._color_mode(),
                "appearance": appearance,
                "first_run_configured": True,
            }
        )
        icons = replace(
            self.icon_settings,
            style=self.icon_style.currentData(),
            automatic_thumbnails=self.auto_thumbnails.isChecked(),
        )
        self._save(draft, icons)

    def _save(self, settings: AppSettings, icons: FileIconSettings) -> None:
        stored_icons = self.icon_settings
        try:
            if icons != self.icon_settings:
                stored_icons = self._icon_store.save(icons, {})
            settings.save()
        except (OSError, ValueError) as error:
            if stored_icons is not self.icon_settings:
                try:
                    self.icon_settings = self._icon_store.restore_preferences(
                        self.icon_settings, stored_icons
                    )
                except (OSError, ValueError) as rollback_error:
                    logger.error(
                        "Could not restore file icon preferences", error=str(rollback_error)
                    )
            logger.warning("Could not complete first-run setup", error=str(error))
            QMessageBox.warning(self, self.windowTitle(), Translations["setup.save_error"])
            return
        self.settings = settings
        self.icon_settings = stored_icons
        super().accept()
