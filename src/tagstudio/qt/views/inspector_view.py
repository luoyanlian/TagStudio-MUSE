# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import math
import typing
from typing import override

import structlog
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QSplitter, QVBoxLayout, QWidget

from tagstudio.core.constants import FFMPEG_HELP_URL
from tagstudio.i18n.translations import Translations
from tagstudio.qt.controllers.field_suggest_box import FieldSuggestBox
from tagstudio.qt.controllers.preview_thumb import PreviewThumb
from tagstudio.qt.controllers.return_button import ReturnButton
from tagstudio.qt.controllers.tag_suggest_box import TagSuggestBox
from tagstudio.qt.mixed.field_containers import FieldContainers
from tagstudio.qt.mixed.file_attributes import FileAttributes
from tagstudio.qt.resource_manager import ResourceManager
from tagstudio.qt.theme_widgets import EmptyDecoration, LaceTrim, RibbonHeading, SakuraEmptyPanel
from tagstudio.qt.themes import minimal_black_enabled, shoujo_enabled
from tagstudio.qt.views.styles.stylesheets import button_style, preview_warning_style

if typing.TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)


class InspectorView(QVBoxLayout):
    def __init__(self, driver: QtDriver, pixel_ratio: float) -> None:
        super().__init__()
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(6)
        rm = ResourceManager()
        self._selected = False
        self.heading = RibbonHeading(Translations["theme.file_details"], details=True)
        self.addWidget(self.heading)

        # Search/Create Boxes
        def ph_text(key: str) -> str:
            return " ".join([Translations[key], Translations["home.search.how_to_exit"]])

        self.field_search_box = FieldSuggestBox(
            driver.lib, driver.settings, ph_text("home.search_or_create_fields")
        )
        self.tag_search_box = TagSuggestBox(
            driver.lib, driver.settings, ph_text("home.search_or_create_tags")
        )

        self.preview_thumb = PreviewThumb(driver.lib, driver)
        self.file_attrs = FileAttributes(driver.lib, driver)
        self.containers = FieldContainers(driver.lib, driver)

        # Visual Preview
        preview_section = QWidget()
        preview_layout = QVBoxLayout(preview_section)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(6)

        # Warning Banner (Missing FFmpeg, etc.)
        self.warning_banner = QWidget()
        self.warning_banner.setObjectName("ffmpeg_widget")
        ffmpeg_warning_layout = QHBoxLayout(self.warning_banner)
        ffmpeg_warning_layout.setContentsMargins(3, 3, 3, 3)
        self.warning_banner.setStyleSheet(preview_warning_style())
        ffmpeg_warning_label = QLabel(
            Translations.format(
                "preview.missing_module.multimedia",
                module=f'<a href="{FFMPEG_HELP_URL}">FFmpeg</a>',
            )
        )
        ffmpeg_warning_label.setWordWrap(True)
        ffmpeg_warning_label.linkActivated.connect(
            lambda x: QDesktopServices.openUrl(FFMPEG_HELP_URL)
        )
        warning_icon = QLabel()
        warning_icon_pixmap = rm.alert.scaled(
            math.floor(20 * pixel_ratio), math.floor(20 * pixel_ratio)
        )
        warning_icon_pixmap.setDevicePixelRatio(pixel_ratio)
        warning_icon.setPixmap(warning_icon_pixmap)
        ffmpeg_warning_layout.addWidget(warning_icon)
        ffmpeg_warning_layout.addWidget(ffmpeg_warning_label)
        ffmpeg_warning_layout.setStretch(1, 1)
        self.warning_banner.hide()

        # File Information
        info_section = QWidget()
        info_layout = QVBoxLayout(info_section)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(6)

        splitter = self.splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Vertical)
        splitter.setHandleWidth(12)

        # Add Tag/Field Buttons
        add_buttons_container = QWidget()
        add_buttons_container.setObjectName("inspectorActions")
        add_buttons_layout = QHBoxLayout(add_buttons_container)
        self._add_buttons_layout = add_buttons_layout
        add_buttons_layout.setContentsMargins(0, 0, 0, 0)
        add_buttons_layout.setSpacing(6)

        self.add_tag_button = ReturnButton(Translations["tag.add"])
        self.add_tag_button.setEnabled(False)
        self.add_tag_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_tag_button.setMinimumHeight(30)
        self.add_tag_button.setProperty("themeRole", "lavender")

        self.add_field_button = ReturnButton(Translations["field.add"])
        self.add_field_button.setEnabled(False)
        self.add_field_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_field_button.setMinimumHeight(30)
        self.add_field_button.setProperty("themeRole", "pink")

        add_buttons_layout.addWidget(self.add_tag_button)
        add_buttons_layout.addWidget(self.add_field_button)
        add_buttons_layout.addWidget(self.tag_search_box)
        add_buttons_layout.addWidget(self.field_search_box)
        add_buttons_container.installEventFilter(self)

        # Finalize Layout
        preview_layout.addWidget(self.preview_thumb)
        info_layout.addWidget(self.warning_banner)
        info_layout.addWidget(self.file_attrs)
        info_layout.addWidget(self.containers)

        splitter.addWidget(preview_section)
        splitter.addWidget(info_section)
        splitter.setStretchFactor(1, 2)

        self.empty_panel = SakuraEmptyPanel()
        self.empty_panel.setObjectName("inspector_empty_panel")
        self.empty_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        empty_layout = QVBoxLayout(self.empty_panel)
        empty_layout.addStretch()
        empty_layout.addWidget(EmptyDecoration())
        empty_text = QLabel(Translations["preview.no_selection"])
        empty_text.setObjectName("shoujoEmptyMessage")
        empty_text.setWordWrap(True)
        empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_text)
        empty_layout.addStretch()
        self.addWidget(splitter, 1)
        self.addWidget(self.empty_panel, 1)
        self.addWidget(LaceTrim())
        self.addWidget(add_buttons_container)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.LayoutRequest and (parent := self.parentWidget()):
            self.update_actions_layout(parent.width())
        return super().eventFilter(watched, event)

    def update_actions_layout(self, width: int) -> None:
        available = width - self.contentsMargins().left() - self.contentsMargins().right()
        preferred = (
            self.add_tag_button.sizeHint().width()
            + self.add_field_button.sizeHint().width()
            + self._add_buttons_layout.spacing()
        )
        direction = (
            QBoxLayout.Direction.TopToBottom
            if preferred > available
            else QBoxLayout.Direction.LeftToRight
        )
        if self._add_buttons_layout.direction() != direction:
            self._add_buttons_layout.setDirection(direction)

    def set_themed_selection(self, selected: bool) -> None:
        self._selected = selected
        themed = shoujo_enabled() or minimal_black_enabled()
        self.splitter.setVisible(selected or not themed)
        self.empty_panel.setVisible(themed and not selected)
        self.refresh_surface_styles()

    def refresh_surface_styles(self) -> None:
        owner = self.parentWidget()
        custom_background = owner is not None and isinstance(
            owner.window().property("backgroundSurfaceOpacity"), int
        )
        use_classic_style = not (custom_background or shoujo_enabled() or minimal_black_enabled())
        sheet = button_style() if use_classic_style else ""
        for button in (self.add_tag_button, self.add_field_button):
            if button.styleSheet() != sheet:
                button.setStyleSheet(sheet)
        self.containers.refresh_interface_theme()
