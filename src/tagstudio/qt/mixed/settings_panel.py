# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import platform
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import structlog
from PySide6.QtCore import Qt
from PySide6.QtGui import QDoubleValidator, QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.enums import ShowFilepathOption, TagClickActionOption
from tagstudio.core.library.alchemy.enums import SortingModeEnum
from tagstudio.i18n.translations import AUTOMATIC_LANGUAGE, LANGUAGES, Translations
from tagstudio.qt.app_settings import (
    DEFAULT_CACHED_THUMB_RES,
    DEFAULT_THUMB_CACHE_SIZE,
    MAX_CACHED_THUMB_RES,
    MIN_CACHED_THUMB_RES,
    MIN_THUMB_CACHE_SIZE,
    AppSettings,
    GridDoubleClickAction,
    PreviewClickAction,
)
from tagstudio.qt.controllers.modal import Modal
from tagstudio.qt.controllers.modal_content import ModalContent

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)


class FunctionSettings(QWidget):
    def __init__(self, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        form = QFormLayout(self)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        reveal = Translations["settings.preview_action.reveal"]
        open_default = Translations["settings.preview_action.open"]
        no_action = Translations["settings.preview_action.disabled"]
        grid_options = [
            (reveal, GridDoubleClickAction.REVEAL),
            (open_default, GridDoubleClickAction.OPEN),
        ]
        if settings.grid_double_click_action is GridDoubleClickAction.DISABLED:
            grid_options.append((no_action, GridDoubleClickAction.DISABLED))
        self.grid_double_click_combobox = self._add_action(
            form, "settings.grid_double_click", grid_options, settings.grid_double_click_action
        )
        self.path_click_combobox = self._add_action(
            form,
            "settings.path_click",
            [(reveal, PreviewClickAction.REVEAL), (no_action, PreviewClickAction.DISABLED)],
            settings.path_click_action,
        )
        self.preview_right_double_click_combobox = self._add_action(
            form,
            "settings.preview_right_double_click",
            grid_options[:2],
            settings.preview_right_double_click_action,
        )
        self.preview_click_combobox = self._add_action(
            form,
            "settings.preview_click",
            [(reveal, PreviewClickAction.REVEAL), (no_action, PreviewClickAction.DISABLED)],
            settings.preview_click_action,
        )
        self.music_card_checkbox = QCheckBox(Translations["settings.music_card_metadata"], self)
        self.music_card_checkbox.setChecked(settings.music_card_metadata is True)
        self._music_preference = settings.music_card_metadata
        self.music_card_checkbox.toggled.connect(self._music_preference_changed)
        form.addRow(self.music_card_checkbox)
        self.autoplay_checkbox = QCheckBox(Translations["settings.autoplay_selection"], self)
        self.autoplay_checkbox.setChecked(settings.autoplay)
        form.addRow(self.autoplay_checkbox)
        self.acceleration_combobox = self._add_action(
            form,
            "settings.video_thumbnail_acceleration",
            [
                (Translations["settings.acceleration.auto"], "auto"),
                (Translations["file_icons.on"], "on"),
                (Translations["file_icons.off"], "off"),
            ],
            settings.video_thumbnail_acceleration,
        )
        self.sorting_mode_combobox = self._add_action(
            form,
            "settings.default_sorting_mode",
            [(Translations[mode.value], mode.value) for mode in SortingModeEnum],
            settings.default_sorting_mode.value,
        )
        self.sorting_direction_combobox = self._add_action(
            form,
            "settings.default_sorting_direction",
            [
                (Translations["sorting.direction.ascending"], "ascending"),
                (Translations["sorting.direction.descending"], "descending"),
            ],
            "ascending" if settings.default_sorting_ascending else "descending",
        )

    def _add_action(
        self,
        form: QFormLayout,
        key: str,
        choices: Sequence[tuple[str, str]],
        value: str,
    ) -> QComboBox:
        selector = QComboBox(self)
        for label, action in choices:
            selector.addItem(label, str(action))
        selector.setCurrentIndex(selector.findData(str(value)))
        text = QLabel(Translations[key], self)
        # WrapLongRows moves the selector below a long label. Wrapping the
        # label itself can squeeze several lines into a single control row.
        text.setBuddy(selector)
        form.addRow(text, selector)
        return selector

    def _music_preference_changed(self, enabled: bool) -> None:
        self._music_preference = enabled

    def values(self) -> dict[str, str | SortingModeEnum | bool | None]:
        return {
            "grid_double_click_action": GridDoubleClickAction(
                self.grid_double_click_combobox.currentData()
            ),
            "preview_click_action": PreviewClickAction(self.preview_click_combobox.currentData()),
            "path_click_action": PreviewClickAction(self.path_click_combobox.currentData()),
            "preview_right_double_click_action": GridDoubleClickAction(
                self.preview_right_double_click_combobox.currentData()
            ),
            "music_card_metadata": self._music_preference,
            "autoplay": self.autoplay_checkbox.isChecked(),
            "video_thumbnail_acceleration": self.acceleration_combobox.currentData(),
            "default_sorting_mode": SortingModeEnum(self.sorting_mode_combobox.currentData()),
            "default_sorting_ascending": (
                self.sorting_direction_combobox.currentData() == "ascending"
            ),
        }


# TODO: Split to use MVC guidelines.
class SettingsPanel(ModalContent):
    driver: QtDriver

    filepath_option_map: dict[ShowFilepathOption, str] = {
        ShowFilepathOption.SHOW_FULL_PATHS: "settings.filepath.option.full",
        ShowFilepathOption.SHOW_RELATIVE_PATHS: "settings.filepath.option.relative",
        ShowFilepathOption.SHOW_FILENAMES_ONLY: "settings.filepath.option.name",
    }

    tag_click_action_map: dict[TagClickActionOption, str] = {
        TagClickActionOption.OPEN_EDIT: "settings.tag_click_action.open_edit",
        TagClickActionOption.SET_SEARCH: "settings.tag_click_action.set_search",
        TagClickActionOption.ADD_TO_SEARCH: "settings.tag_click_action.add_to_search",
    }

    date_format_map: dict[str, str] = {
        "%d/%m/%y": "21/08/24",
        "%d/%m/%Y": "21/08/2024",
        "%d.%m.%y": "21.08.24",
        "%d.%m.%Y": "21.08.2024",
        "%d-%m-%y": "21-08-24",
        "%d-%m-%Y": "21-08-2024",
        "%x": "08/21/24",
        "%m/%d/%Y": "08/21/2024",
        "%m-%d-%y": "08-21-24",
        "%m-%d-%Y": "08-21-2024",
        "%m.%d.%y": "08.21.24",
        "%m.%d.%Y": "08.21.2024",
        "%Y/%m/%d": "2024/08/21",
        "%Y-%m-%d": "2024-08-21",
        "%Y.%m.%d": "2024.08.21",
    }

    def __init__(self, driver: QtDriver):
        super().__init__()
        # set these "constants" because language will be loaded from config shortly after startup
        # and we want to use the current language for the dropdowns

        self.driver = driver
        self.setMinimumSize(400, 500)

        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 6, 0, 0)

        self.library_settings_container = QWidget()
        self.localization_settings_container = QWidget()
        self.media_settings_container = QWidget()

        # Tabs
        self.tab_widget = QTabWidget()

        self.__build_global_settings()
        self.tab_widget.addTab(self.global_settings_container, Translations["settings.global"])

        self.function_settings = FunctionSettings(self.driver.settings)
        self.grid_double_click_combobox = self.function_settings.grid_double_click_combobox
        self.preview_click_combobox = self.function_settings.preview_click_combobox
        self.tab_widget.addTab(self.function_settings, Translations["settings.function"])

        self.__build_localization_settings()
        self.tab_widget.addTab(
            self.localization_settings_container, Translations["settings.localization"]
        )

        self.__build_media_settings()
        self.tab_widget.addTab(self.media_settings_container, Translations["settings.media"])

        # self.__build_library_settings()
        # self.tab_widget.addTab(self.library_settings_container, Translations["settings.library"])

        self.root_layout.addWidget(self.tab_widget)

        # Restart Label
        self.restart_label = QLabel(Translations["settings.restart_required"])
        self.restart_label.setHidden(True)
        self.restart_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.root_layout.addStretch(1)
        self.root_layout.addWidget(self.restart_label)

        self.__update_restart_label()

    def __update_restart_label(self):
        show_label = self.language_combobox.currentData() != self.driver.applied_language_mode
        self.restart_label.setHidden(not show_label)

    def __build_global_settings(self):
        self.global_settings_container = QWidget()
        form_layout = QFormLayout(self.global_settings_container)
        form_layout.setContentsMargins(6, 6, 6, 6)

        # Reopen Library on Start
        self.open_last_lib_checkbox = QCheckBox()
        self.open_last_lib_checkbox.setChecked(self.driver.settings.open_last_loaded_on_startup)
        form_layout.addRow(
            Translations["settings.open_library_on_start"], self.open_last_lib_checkbox
        )

        # Scan for new files when a library is opened
        self.scan_files_on_open_checkbox = QCheckBox()
        self.scan_files_on_open_checkbox.setChecked(self.driver.settings.scan_files_on_open)
        form_layout.addRow(
            Translations["settings.scan_files_on_open"], self.scan_files_on_open_checkbox
        )

        self.watch_library_checkbox = QCheckBox()
        self.watch_library_checkbox.setChecked(self.driver.settings.watch_library)
        if platform.system() == "Windows":
            form_layout.addRow(Translations["settings.watch_library"], self.watch_library_checkbox)

        # Show Filenames in Grid
        self.show_filenames_checkbox = QCheckBox()
        self.show_filenames_checkbox.setChecked(self.driver.settings.show_filenames_in_grid)
        form_layout.addRow(
            Translations["settings.show_filenames_in_grid"], self.show_filenames_checkbox
        )

        # Show Filepath
        self.filepath_combobox = QComboBox()
        for k in SettingsPanel.filepath_option_map:
            self.filepath_combobox.addItem(Translations[SettingsPanel.filepath_option_map[k]], k)
        filepath_option: ShowFilepathOption = self.driver.settings.show_filepath
        if filepath_option not in SettingsPanel.filepath_option_map:
            filepath_option = ShowFilepathOption.DEFAULT
        self.filepath_combobox.setCurrentIndex(
            list(SettingsPanel.filepath_option_map.keys()).index(filepath_option)
        )
        form_layout.addRow(Translations["settings.filepath.label"], self.filepath_combobox)

        # Tag Click Action
        self.tag_click_action_combobox = QComboBox()
        for k in SettingsPanel.tag_click_action_map:
            self.tag_click_action_combobox.addItem(
                Translations[SettingsPanel.tag_click_action_map[k]], k
            )
        tag_click_action = self.driver.settings.tag_click_action
        if tag_click_action not in SettingsPanel.tag_click_action_map:
            tag_click_action = TagClickActionOption.DEFAULT
        self.tag_click_action_combobox.setCurrentIndex(
            list(SettingsPanel.tag_click_action_map.keys()).index(tag_click_action)
        )
        form_layout.addRow(
            Translations["settings.tag_click_action.label"], self.tag_click_action_combobox
        )

        # Open Edit Window When Creating a Tag
        self.edit_tag_on_create_checkbox = QCheckBox()
        self.edit_tag_on_create_checkbox.setChecked(self.driver.settings.edit_tag_on_create)
        form_layout.addRow(
            Translations["settings.edit_tag_on_create"], self.edit_tag_on_create_checkbox
        )

        # Open Edit Window When Adding a Field
        self.edit_field_on_add_checkbox = QCheckBox()
        self.edit_field_on_add_checkbox.setChecked(self.driver.settings.edit_field_on_add)
        form_layout.addRow(
            Translations["settings.edit_field_on_add"], self.edit_field_on_add_checkbox
        )

        # Keep Tag/Field Suggest Boxes Open After Adding Items
        self.keep_suggest_boxes_open_checkbox = QCheckBox()
        self.keep_suggest_boxes_open_checkbox.setChecked(
            self.driver.settings.keep_suggest_boxes_open
        )
        form_layout.addRow(
            Translations["settings.keep_suggest_boxes_open"], self.keep_suggest_boxes_open_checkbox
        )

        # Don't Create New Items on Enter
        self.dont_create_items_on_enter_checkbox = QCheckBox()
        self.dont_create_items_on_enter_checkbox.setChecked(
            self.driver.settings.dont_create_items_on_enter
        )
        form_layout.addRow(
            Translations["settings.dont_create_items_on_enter"],
            self.dont_create_items_on_enter_checkbox,
        )

        # Sort Added Tags After Other Results in Suggest Box
        self.sort_added_tags_last_checkbox = QCheckBox()
        self.sort_added_tags_last_checkbox.setChecked(self.driver.settings.sort_added_tags_last)
        form_layout.addRow(
            Translations["settings.sort_added_tags_last"], self.sort_added_tags_last_checkbox
        )

        # Invert Suggest Box Scrolling
        self.invert_suggest_box_scroll_checkbox = QCheckBox()
        self.invert_suggest_box_scroll_checkbox.setChecked(
            self.driver.settings.invert_suggest_box_scroll
        )
        form_layout.addRow(
            Translations["settings.invert_suggest_box_scroll"],
            self.invert_suggest_box_scroll_checkbox,
        )

    def __build_library_settings(self):  # pyright: ignore[reportUnusedFunction]
        form_layout = QFormLayout(self.library_settings_container)
        form_layout.setContentsMargins(6, 6, 6, 6)

        todo_label = QLabel("TODO")
        form_layout.addRow(todo_label)

    def __build_media_settings(self):
        form_layout = QFormLayout(self.media_settings_container)
        form_layout.setContentsMargins(6, 6, 6, 6)

        # Autoplay
        self.autoplay_checkbox = QCheckBox()
        self.autoplay_checkbox.setChecked(self.driver.settings.autoplay)
        # Keep the original Media tab shortcut in sync with the shared Function Settings.
        self.autoplay_checkbox.toggled.connect(self.function_settings.autoplay_checkbox.setChecked)
        self.function_settings.autoplay_checkbox.toggled.connect(self.autoplay_checkbox.setChecked)
        form_layout.addRow(Translations["media_player.autoplay"], self.autoplay_checkbox)

        self.allow_archive_previews = QCheckBox()
        self.allow_archive_previews.setChecked(self.driver.settings.allow_archive_previews)
        self.allow_archive_previews.setToolTip(Translations["settings.archive_preview_limit"])
        form_layout.addRow(
            Translations["settings.allow_archive_previews"], self.allow_archive_previews
        )

        # Thumbnail Cache Size
        self.thumb_cache_size_container = QWidget()
        self.thumb_cache_size_layout = QHBoxLayout(self.thumb_cache_size_container)
        self.thumb_cache_size_layout.setContentsMargins(0, 0, 0, 0)
        self.thumb_cache_size_layout.setSpacing(6)
        self.thumb_cache_size = QLineEdit()
        self.thumb_cache_size.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.thumb_cache_size_validator = QDoubleValidator(
            MIN_THUMB_CACHE_SIZE, 1_000_000_000, 2
        )  # High limit
        self.thumb_cache_size.setValidator(self.thumb_cache_size_validator)
        self.thumb_cache_size.setText(
            str(max(self.driver.settings.thumb_cache_size, MIN_THUMB_CACHE_SIZE)).removesuffix(".0")
        )
        self.thumb_cache_size_layout.addWidget(self.thumb_cache_size)
        self.thumb_cache_size_layout.setStretch(1, 2)
        self.thumb_cache_size_layout.addWidget(QLabel("MiB"))
        form_layout.addRow(
            Translations["settings.thumb_cache_size.label"], self.thumb_cache_size_container
        )

        # Cached Thumbnail Resolution
        self.cached_thumb_res_container = QWidget()
        self.cached_thumb_res_layout = QHBoxLayout(self.cached_thumb_res_container)
        self.cached_thumb_res_layout.setContentsMargins(0, 0, 0, 0)
        self.cached_thumb_res_layout.setSpacing(6)
        self.cached_thumb_res = QLineEdit()
        self.cached_thumb_res.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.cached_thumb_res_validator = QIntValidator(MIN_CACHED_THUMB_RES, MAX_CACHED_THUMB_RES)
        self.cached_thumb_res.setValidator(self.cached_thumb_res_validator)
        self.cached_thumb_res.setText(str(self.driver.settings.cached_thumb_resolution))
        self.cached_thumb_res_layout.addWidget(self.cached_thumb_res)
        self.cached_thumb_res_layout.setStretch(1, 2)
        self.cached_thumb_res_layout.addWidget(QLabel("px"))
        form_layout.addRow(
            Translations["settings.cached_thumb_resolution.label"], self.cached_thumb_res_container
        )

    def __build_localization_settings(self):
        form_layout = QFormLayout(self.localization_settings_container)
        form_layout.setContentsMargins(6, 6, 6, 6)

        # Language
        self.language_combobox = QComboBox()
        translated_langs = [(Translations[f"language.{lang}"], lang) for lang in LANGUAGES]
        translated_langs.sort(key=lambda x: x[0])

        self.language_combobox.addItem(Translations["language.auto"], AUTOMATIC_LANGUAGE)
        for lang in translated_langs:
            self.language_combobox.addItem(lang[0], lang[1])
        self.language_combobox.setCurrentIndex(
            self.language_combobox.findData(self.driver.settings.language)
        )
        self.language_combobox.currentIndexChanged.connect(self.__update_restart_label)
        form_layout.addRow(Translations["settings.language"], self.language_combobox)

        # Date Format
        self.dateformat_combobox = QComboBox()
        for k in SettingsPanel.date_format_map:
            self.dateformat_combobox.addItem(SettingsPanel.date_format_map[k], k)
        dateformat: str = self.driver.settings.date_format
        if dateformat not in SettingsPanel.date_format_map:
            dateformat = "%x"
        self.dateformat_combobox.setCurrentIndex(
            list(SettingsPanel.date_format_map.keys()).index(dateformat)
        )
        self.dateformat_combobox.currentIndexChanged.connect(self.__update_restart_label)
        form_layout.addRow(Translations["settings.dateformat.label"], self.dateformat_combobox)

        # 24-Hour Format
        self.hourformat_checkbox = QCheckBox()
        self.hourformat_checkbox.setChecked(self.driver.settings.hour_format)
        form_layout.addRow(Translations["settings.hourformat.label"], self.hourformat_checkbox)

        # Zero-padding
        self.zeropadding_checkbox = QCheckBox()
        self.zeropadding_checkbox.setChecked(self.driver.settings.zero_padding)
        form_layout.addRow(Translations["settings.zeropadding.label"], self.zeropadding_checkbox)

    def get_settings(self) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny]
        return {
            "language": self.language_combobox.currentData(),
            "open_last_loaded_on_startup": self.open_last_lib_checkbox.isChecked(),
            "allow_archive_previews": self.allow_archive_previews.isChecked(),
            "thumb_cache_size": max(
                float(self.thumb_cache_size.text() or DEFAULT_THUMB_CACHE_SIZE),
                MIN_THUMB_CACHE_SIZE,
            ),
            "cached_thumb_resolution": min(
                max(
                    int(self.cached_thumb_res.text() or DEFAULT_CACHED_THUMB_RES),
                    MIN_CACHED_THUMB_RES,
                ),
                MAX_CACHED_THUMB_RES,
            ),
            "scan_files_on_open": self.scan_files_on_open_checkbox.isChecked(),
            "watch_library": self.watch_library_checkbox.isChecked(),
            "show_filenames_in_grid": self.show_filenames_checkbox.isChecked(),
            "show_filepath": self.filepath_combobox.currentData(),
            "tag_click_action": self.tag_click_action_combobox.currentData(),
            **self.function_settings.values(),
            "edit_tag_on_create": self.edit_tag_on_create_checkbox.isChecked(),
            "edit_field_on_add": self.edit_field_on_add_checkbox.isChecked(),
            "keep_suggest_boxes_open": self.keep_suggest_boxes_open_checkbox.isChecked(),
            "dont_create_items_on_enter": self.dont_create_items_on_enter_checkbox.isChecked(),
            "sort_added_tags_last": self.sort_added_tags_last_checkbox.isChecked(),
            "invert_suggest_box_scroll": self.invert_suggest_box_scroll_checkbox.isChecked(),
            "date_format": self.dateformat_combobox.currentData(),
            "hour_format": self.hourformat_checkbox.isChecked(),
            "zero_padding": self.zeropadding_checkbox.isChecked(),
        }

    def update_settings(self, driver: QtDriver):
        settings = self.get_settings()
        changed = {key for key, value in settings.items() if getattr(driver.settings, key) != value}
        try:
            driver.settings.model_copy(update=settings).save()
        except OSError:
            QMessageBox.warning(
                self, Translations["settings.title"], Translations["appearance.save_error"]
            )
            return
        for key, value in settings.items():
            setattr(driver.settings, key, value)
        inspector = driver.main_window.preview_panel
        if "autoplay" in changed:
            # Saving a preference isn't a new selection. Keep the current media device open.
            inspector.layout().preview_thumb.sync_autoplay_action()
        if "watch_library" in changed:
            driver.sync_library_watcher()
        if "music_card_metadata" in changed:
            driver.refresh_music_card_names()
        if changed & {"default_sorting_mode", "default_sorting_ascending"}:
            driver.apply_default_sorting()

        previews_changed = changed & {"allow_archive_previews", "cached_thumb_resolution"}
        if previews_changed and driver.lib.library_dir is not None:
            driver.update_thumbs()
        if previews_changed and not inspector.layout().preview_thumb.has_media_selection():
            inspector.set_selection(driver.selected)
        elif changed & {
            "show_filepath", "path_click_action", "date_format", "hour_format", "zero_padding"
        }:
            inspector.refresh_file_display()
        if "show_filepath" not in changed:
            return
        driver.update_recent_lib_menu()
        library_directory = driver.lib.library_dir
        if settings["show_filepath"] == ShowFilepathOption.SHOW_FULL_PATHS:
            display_path = library_directory or ""
        else:
            display_path = library_directory.name if library_directory else ""
        driver.main_window.setWindowTitle(
            Translations.format("app.title", base_title=driver.base_title, library_dir=display_path)
        )

    @classmethod
    def build_modal(cls, driver: QtDriver) -> Modal:
        settings_panel = cls(driver)

        modal = Modal(
            content_widget=settings_panel,
            window_title=Translations["settings.title"],
            is_savable=True,
        )
        modal.saved.connect(lambda: settings_panel.update_settings(driver))
        modal.layout().title_label.setVisible(False)

        return modal
