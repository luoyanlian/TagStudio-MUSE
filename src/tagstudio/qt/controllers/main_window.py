# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

# TODO: Split view and logic, split classes into individual files

import typing
from collections.abc import Callable
from pathlib import Path
from typing import cast, override

import structlog
from PIL import ImageQt
from PySide6 import QtCore, QtGui
from PySide6.QtCore import (
    QEvent,
    QMetaObject,
    QModelIndex,
    QRectF,
    QSettings,
    QSize,
    QStringListModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QCompleter,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMenuBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.enums import AppCacheItems, ShowFilepathOption
from tagstudio.core.library.alchemy.enums import SortingModeEnum
from tagstudio.i18n.platform_strings import trash_term
from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import AppearanceSettings
from tagstudio.qt.appearance import (
    background_surface,
    background_veil,
    content_background_opacity,
    draw_window_background,
    window_surface_styles,
)
from tagstudio.qt.controllers.inspector import Inspector
from tagstudio.qt.helpers.mnemonics import assign_mnemonics
from tagstudio.qt.mixed.landing import LandingWidget
from tagstudio.qt.mixed.pagination import Pagination
from tagstudio.qt.resource_manager import ResourceManager
from tagstudio.qt.theme_widgets import LaceTrim, draw_screentone, paint_menu_decoration
from tagstudio.qt.themes import (
    MINIMAL_BLACK_ASSETS,
    minimal_black_enabled,
    sakura_style,
    shoujo_enabled,
)
from tagstudio.qt.views.layouts.thumb_grid_layout import ThumbGridLayout
from tagstudio.qt.views.styles.color_overlay import auto_theme_overlay
from tagstudio.qt.views.styles.stylesheets import checkbox_style
from tagstudio.qt.views.tag_search_picker import TagSearchPicker

# Only import for type checking/autocompletion, will not be imported at runtime.
if typing.TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver


logger = structlog.get_logger(__name__)


class AdaptiveToolbar(QFrame):
    """Keep related controls together when there is no room for a single row."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self.setObjectName(name)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._flow = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._flow.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._flow.setContentsMargins(0, 0, 0, 0)
        self.primary, self.secondary = QWidget(self), QWidget(self)
        self.leading = QHBoxLayout(self.primary)
        self.trailing = QHBoxLayout(self.secondary)
        self.leading.setContentsMargins(0, 0, 0, 0)
        self.trailing.setContentsMargins(0, 0, 0, 0)
        self._flow.addWidget(self.primary, stretch=1)
        self._flow.addWidget(self.secondary, alignment=Qt.AlignmentFlag.AlignRight)

    @override
    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        if not hasattr(self, "secondary"):
            return hint
        margins = self._flow.contentsMargins()
        hint.setWidth(
            max(self.primary.minimumSizeHint().width(), self.secondary.minimumSizeHint().width())
            + margins.left()
            + margins.right()
        )
        return hint

    @override
    def event(self, event: QEvent) -> bool:
        result = super().event(event)
        if hasattr(self, "secondary") and event.type() in (
            QEvent.Type.Resize, QEvent.Type.LayoutRequest, QEvent.Type.Show,
        ):
            margins = self._flow.contentsMargins()
            available = self.width() - margins.left() - margins.right()
            combined = (
                self.primary.sizeHint().width()
                + self.secondary.sizeHint().width()
                + self._flow.spacing()
            )
            direction = (
                QBoxLayout.Direction.TopToBottom if combined > available
                else QBoxLayout.Direction.LeftToRight
            )
            if self._flow.direction() != direction:
                self._flow.setDirection(direction)
        return result


class MainMenuBar(QMenuBar):
    file_menu: QMenu
    open_library_action: QAction
    open_recent_library_menu: QMenu
    save_library_backup_action: QAction
    settings_action: QAction
    open_on_start_action: QAction
    refresh_dir_action: QAction
    close_library_action: QAction

    edit_menu: QMenu
    select_all_action: QAction
    select_inverse_action: QAction
    clear_select_action: QAction
    copy_fields_action: QAction
    paste_fields_action: QAction
    delete_file_action: QAction
    ignore_modal_action: QAction
    field_template_manager_action: QAction
    color_manager_action: QAction

    view_menu: QMenu
    show_filenames_action: QAction

    tags_menu: QMenu
    new_tag_action: QAction
    add_tag_to_selected_action: QAction
    remove_tags_from_selected_action: QAction
    tag_manager_action: QAction

    tools_menu: QMenu
    fix_unlinked_entries_action: QAction
    fix_dupe_files_action: QAction

    macros_menu: QMenu
    folders_to_tags_action: QAction

    help_menu: QMenu
    changelog_action: QAction
    about_action: QAction

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)

        self.setup_file_menu()
        self.setup_edit_menu()
        self.setup_view_menu()
        self.setup_thumbnail_shortcuts()
        self.setup_tags_menu()
        self.setup_tools_menu()
        self.setup_macros_menu()
        self.setup_help_menu()
        self.appearance_menu = QMenu(Translations["menu.appearance"], self)
        self.appearance_action = self.appearance_menu.addAction(
            Translations["appearance.customize"]
        )
        self.file_icon_settings_action = self.appearance_menu.addAction(
            Translations["file_icons.title"]
        )
        self.theme_menu = self.appearance_menu.addMenu(Translations["theme.menu"])
        self.addMenu(self.appearance_menu)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        paint_menu_decoration(self)

    def setup_file_menu(self):
        self.file_menu = QMenu(Translations["menu.file"], self)

        # Open/Create Library
        self.open_library_action = QAction(Translations["menu.file.open_create_library"], self)
        self.open_library_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_O,
            )
        )
        self.open_library_action.setToolTip("Ctrl+O")
        self.file_menu.addAction(self.open_library_action)
        self.manage_libraries_action = self.file_menu.addAction(Translations["managed.manage"])
        self.rename_library_action = self.file_menu.addAction(
            Translations["managed.rename_current"]
        )
        self.rename_library_action.setEnabled(False)

        # Open Recent
        self.open_recent_library_menu = QMenu(Translations["menu.file.open_recent_library"], self)
        self.file_menu.addMenu(self.open_recent_library_menu)

        # Save Library Backup
        self.save_library_backup_action = QAction(Translations["menu.file.save_backup"], self)
        self.save_library_backup_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(
                    QtCore.Qt.KeyboardModifier.ControlModifier
                    | QtCore.Qt.KeyboardModifier.ShiftModifier
                ),
                QtCore.Qt.Key.Key_S,
            )
        )
        self.save_library_backup_action.setStatusTip("Ctrl+Shift+S")
        self.save_library_backup_action.setEnabled(False)
        self.file_menu.addAction(self.save_library_backup_action)

        self.file_menu.addSeparator()

        # Settings...
        self.settings_action = QAction(Translations["menu.settings"], self)
        self.file_menu.addAction(self.settings_action)

        # Open Library on Start
        self.open_on_start_action = QAction(Translations["settings.open_library_on_start"], self)
        self.open_on_start_action.setCheckable(True)
        self.file_menu.addAction(self.open_on_start_action)

        self.file_menu.addSeparator()

        # Refresh Directories
        self.refresh_dir_action = QAction(Translations["menu.file.refresh_directories"], self)
        self.refresh_dir_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_R,
            )
        )
        self.refresh_dir_action.setStatusTip("Ctrl+R")
        self.refresh_dir_action.setEnabled(False)
        self.file_menu.addAction(self.refresh_dir_action)

        self.file_menu.addSeparator()

        # Close Library
        self.close_library_action = QAction(Translations["menu.file.close_library"], self)
        self.close_library_action.setEnabled(False)
        self.file_menu.addAction(self.close_library_action)

        self.file_menu.addSeparator()

        assign_mnemonics(self.file_menu)
        self.addMenu(self.file_menu)

    def setup_edit_menu(self):
        self.edit_menu = QMenu(Translations["generic.edit_alt"], self)

        # Select All
        self.select_all_action = QAction(Translations["select.all"], self)
        self.select_all_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_A,
            )
        )
        self.select_all_action.setToolTip("Ctrl+A")
        self.select_all_action.setEnabled(False)
        self.edit_menu.addAction(self.select_all_action)

        # Invert Selection
        self.select_inverse_action = QAction(Translations["select.inverse"], self)
        self.select_inverse_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(
                    QtCore.Qt.KeyboardModifier.ControlModifier
                    ^ QtCore.Qt.KeyboardModifier.ShiftModifier
                ),
                QtCore.Qt.Key.Key_I,
            )
        )
        self.select_inverse_action.setToolTip("Ctrl+Shift+I")
        self.select_inverse_action.setEnabled(False)
        self.edit_menu.addAction(self.select_inverse_action)

        # Clear Selection
        self.clear_select_action = QAction(Translations["select.clear"], self)
        self.clear_select_action.setEnabled(False)
        self.clear_select_action.setToolTip("Esc")
        self.edit_menu.addAction(self.clear_select_action)

        # Copy Fields
        self.copy_fields_action = QAction(Translations["edit.copy_fields"], self)
        self.copy_fields_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_C,
            )
        )
        self.copy_fields_action.setToolTip("Ctrl+C")
        self.copy_fields_action.setEnabled(False)
        self.edit_menu.addAction(self.copy_fields_action)

        # Paste Fields
        self.paste_fields_action = QAction(Translations["edit.paste_fields"], self)
        self.paste_fields_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_V,
            )
        )
        self.paste_fields_action.setToolTip("Ctrl+V")
        self.paste_fields_action.setEnabled(False)
        self.edit_menu.addAction(self.paste_fields_action)

        # Move Files to trash
        self.delete_file_action = QAction(
            Translations.format("menu.delete_selected_files_ambiguous", trash_term=trash_term()),
            self,
        )
        self.delete_file_action.setShortcut(QtCore.Qt.Key.Key_Delete)
        self.delete_file_action.setEnabled(False)
        self.edit_menu.addAction(self.delete_file_action)

        self.edit_menu.addSeparator()

        # Ignore Files and Directories (.ts_ignore System)
        self.ignore_modal_action = QAction(Translations["management.rules"], self)
        self.ignore_modal_action.setEnabled(False)
        self.edit_menu.addAction(self.ignore_modal_action)

        # Color Manager
        self.color_manager_action = QAction(Translations["edit.color_manager"], self)
        self.color_manager_action.setEnabled(False)
        self.edit_menu.addAction(self.color_manager_action)

        # Manage Field Templates
        self.field_template_manager_action = QAction(
            Translations["menu.edit.manage_field_templates"], self
        )
        self.field_template_manager_action.setEnabled(False)
        self.edit_menu.addAction(self.field_template_manager_action)

        assign_mnemonics(self.edit_menu)
        self.addMenu(self.edit_menu)

    def setup_view_menu(self):
        self.view_menu = QMenu(Translations["menu.view"], self)

        self.library_info_action = QAction(Translations["menu.view.library_info"])
        self.library_info_action.setEnabled(False)
        self.view_menu.addAction(self.library_info_action)

        # show_libs_list_action = QAction(Translations["settings.show_recent_libraries"], menu_bar)
        # show_libs_list_action.setCheckable(True)
        # show_libs_list_action.setChecked(self.settings.show_library_list)

        self.show_filenames_action = QAction(Translations["settings.show_filenames_in_grid"], self)
        self.show_filenames_action.setCheckable(True)
        self.view_menu.addAction(self.show_filenames_action)

        assign_mnemonics(self.view_menu)
        self.addMenu(self.view_menu)

    def setup_thumbnail_shortcuts(self):
        self.increase_thumbnail_size_action = QAction(
            Translations["menu.view.increase_thumbnail_size"], self
        )
        self.increase_thumbnail_size_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_Plus,
            )
        )
        self.increase_thumbnail_size_action.setToolTip("Ctrl++")

        self.decrease_thumbnail_size_action = QAction(
            Translations["menu.view.decrease_thumbnail_size"], self
        )
        self.decrease_thumbnail_size_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_Minus,
            )
        )
        self.decrease_thumbnail_size_action.setToolTip("Ctrl+-")

    def setup_tags_menu(self):
        self.tags_menu = QMenu(Translations["menu.tags"], self)

        # Add Tag to Selected
        self.add_tag_to_selected_action = QAction(Translations["tags.apply_existing"], self)
        self.add_tag_to_selected_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(
                    QtCore.Qt.KeyboardModifier.ControlModifier
                    ^ QtCore.Qt.KeyboardModifier.ShiftModifier
                ),
                QtCore.Qt.Key.Key_T,
            )
        )
        self.add_tag_to_selected_action.setToolTip("Ctrl+Shift+T")
        self.add_tag_to_selected_action.setEnabled(False)
        self.tags_menu.addAction(self.add_tag_to_selected_action)

        self.remove_tags_from_selected_action = QAction(
            Translations["tags.remove_from_selection"], self
        )
        self.remove_tags_from_selected_action.setEnabled(False)
        self.tags_menu.addAction(self.remove_tags_from_selected_action)

        self.tags_menu.addSeparator()

        # New Tag
        self.new_tag_action = QAction(Translations["menu.edit.new_tag"], self)
        self.new_tag_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_N,
            )
        )
        self.new_tag_action.setToolTip("Ctrl+N")
        self.new_tag_action.setEnabled(False)
        self.tags_menu.addAction(self.new_tag_action)

        self.tags_menu.addSeparator()

        # Manage Tags
        self.tag_manager_action = QAction(Translations["tags.manage_edit"], self)
        self.tag_manager_action.setShortcut(
            QtCore.QKeyCombination(
                QtCore.Qt.KeyboardModifier(QtCore.Qt.KeyboardModifier.ControlModifier),
                QtCore.Qt.Key.Key_M,
            )
        )
        self.tag_manager_action.setEnabled(False)
        self.tag_manager_action.setToolTip("Ctrl+M")
        self.tags_menu.addAction(self.tag_manager_action)

        assign_mnemonics(self.tags_menu)
        self.addMenu(self.tags_menu)

    def setup_tools_menu(self):
        self.tools_menu = QMenu(Translations["menu.tools"], self)

        # Fix Unlinked Entries
        self.fix_unlinked_entries_action = QAction(
            Translations["menu.tools.fix_unlinked_entries"], self
        )
        self.fix_unlinked_entries_action.setEnabled(False)
        self.tools_menu.addAction(self.fix_unlinked_entries_action)

        # Fix Duplicate Files
        self.fix_dupe_files_action = QAction(Translations["menu.tools.fix_duplicate_files"], self)
        self.fix_dupe_files_action.setEnabled(False)
        self.tools_menu.addAction(self.fix_dupe_files_action)

        assign_mnemonics(self.tools_menu)
        self.addMenu(self.tools_menu)

    def setup_macros_menu(self):
        self.macros_menu = QMenu(Translations["menu.macros"], self)

        self.folders_to_tags_action = QAction(Translations["folder_tags.menu"], self)
        self.folders_to_tags_action.setEnabled(False)
        self.macros_menu.addAction(self.folders_to_tags_action)

        assign_mnemonics(self.macros_menu)
        self.addMenu(self.macros_menu)

    def setup_help_menu(self):
        self.help_menu = QMenu(Translations["menu.help"], self)

        self.about_action = QAction(Translations["menu.help.about"], self)
        self.help_menu.addAction(self.about_action)

        self.changelog_action = QAction(Translations["menu.help.changelog"], self)
        self.help_menu.addAction(self.changelog_action)

        assign_mnemonics(self.help_menu)
        self.addMenu(self.help_menu)

    def rebuild_open_recent_library_menu(
        self,
        libraries: list[Path],
        show_filepath: ShowFilepathOption,
        open_library_callback: Callable[[Path], None],
        clear_libraries_callback: Callable[[], None],
    ):
        actions: list[QAction] = []
        for path in libraries:
            action = QAction(self.open_recent_library_menu)
            if show_filepath == ShowFilepathOption.SHOW_FULL_PATHS:
                action.setText(str(path))
            else:
                action.setText(str(path.name))
            action.triggered.connect(lambda checked=False, p=path: open_library_callback(p))
            actions.append(action)

        clear_recent_action = QAction(
            Translations["menu.file.clear_recent_libraries"], self.open_recent_library_menu
        )
        clear_recent_action.triggered.connect(clear_libraries_callback)
        actions.append(clear_recent_action)

        # Clear previous actions
        for action in self.open_recent_library_menu.actions():
            self.open_recent_library_menu.removeAction(action)

        # Add new actions
        for action in actions:
            self.open_recent_library_menu.addAction(action)

        # Only enable add "clear recent" if there are still recent libraries.
        if len(actions) > 1:
            self.open_recent_library_menu.setDisabled(False)
            self.open_recent_library_menu.addSeparator()
            self.open_recent_library_menu.addAction(clear_recent_action)
        else:
            self.open_recent_library_menu.setDisabled(True)


class SearchField(QLineEdit):
    candidates_requested = Signal()
    edit_ended = Signal()

    @override
    def focusInEvent(self, arg__1: QtGui.QFocusEvent) -> None:
        super().focusInEvent(arg__1)
        self.candidates_requested.emit()

    @override
    def focusOutEvent(self, arg__1: QtGui.QFocusEvent) -> None:
        super().focusOutEvent(arg__1)
        if arg__1.reason() != Qt.FocusReason.PopupFocusReason:
            self.edit_ended.emit()

    @override
    def mousePressEvent(self, arg__1: QtGui.QMouseEvent) -> None:
        super().mousePressEvent(arg__1)
        self.candidates_requested.emit()


class TagSearchCompleter(QCompleter):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._candidates = QStringListModel(self)
        self._replacements: dict[str, str] = {}
        self.setModel(self._candidates)
        self.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)

    def set_candidates(self, replacements: dict[str, str]) -> None:
        self._replacements = replacements
        self._candidates.setStringList(list(replacements))

    @override
    def pathFromIndex(self, index: QModelIndex) -> str:
        return self._replacements.get(index.data(), "")


class InspectorSplitter(QSplitter):
    """Keep the user-selected width as the window's available space changes."""

    def __init__(self, cache: QSettings) -> None:
        super().__init__()
        self._cache = cache
        saved_width = cache.value(AppCacheItems.INSPECTOR_WIDTH, 0, type=int)
        self._preferred_width = (
            saved_width if isinstance(saved_width, int) and saved_width > 0 else 320
        )
        self._effective_width = 0
        self.setChildrenCollapsible(False)
        self.splitterMoved.connect(self._remember_inspector_width)

    @override
    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if (
            event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.LayoutRequest)
            and self.count() == 2
            and self.isVisible()
        ):
            self._restore_inspector_width()
        return handled

    def _restore_inspector_width(self) -> None:
        area = self.contentsRect()
        handle = self.handle(1)
        if handle is None:
            return
        end = area.right() + 1 - handle.width()
        leftmost, rightmost = cast(tuple[int, int], self.getRange(1))
        width = min(max(self._preferred_width, end - rightmost), end - leftmost)
        if self.sizes()[1] != width:
            self.setSizes([end - area.x() - width, width])
        self._effective_width = self.sizes()[1]

    def _remember_inspector_width(self, _position: int, _index: int) -> None:
        width = self.sizes()[1]
        if width > 0 and width != self._effective_width:
            self._effective_width = width
            self._preferred_width = width
            self._cache.setValue(AppCacheItems.INSPECTOR_WIDTH, width)


# View Component
class MainWindow(QMainWindow):
    THUMB_SIZES: list[tuple[str, int]] = [
        ("home.thumbnail_size.extra_large", 256),
        ("home.thumbnail_size.large", 192),
        ("home.thumbnail_size.medium", 128),
        ("home.thumbnail_size.small", 96),
        ("home.thumbnail_size.mini", 76),
    ]

    def __init__(self, driver: QtDriver, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.rm = ResourceManager()
        self._ui_cache = driver.cached_values

        # region Type declarations for variables that will be initialized in methods
        # initialized in setup_search_bar
        self.search_bar_layout: QHBoxLayout
        self.back_button: QPushButton
        self.forward_button: QPushButton
        self.search_field: SearchField
        self.search_field_completion_list: QStringListModel
        self.search_field_completer: QCompleter
        self.search_button: QPushButton

        # initialized in setup_extra_input_bar
        self.extra_input_layout: QHBoxLayout
        self.sorting_mode_combobox: QComboBox
        self.sorting_direction_combobox: QComboBox
        self.thumb_size_combobox: QComboBox

        # initialized in setup_content
        self.content_layout: QHBoxLayout
        self.content_splitter: QSplitter

        # initialized in setup_entry_list
        self.entry_list_container: QWidget
        self.entry_list_layout: QVBoxLayout
        self.entry_scroll_area: QScrollArea
        self.thumb_grid: QWidget
        self.thumb_layout: ThumbGridLayout
        self.landing_widget: LandingWidget
        self.pagination: Pagination

        # initialized in setup_preview_panel
        self.preview_panel: Inspector
        # endregion

        if not self.objectName():
            self.setObjectName("MainWindow")
        self.resize(1316, 740)

        self.setup_menu_bar()

        self.setup_central_widget(driver)

        self.setup_status_bar()
        self._normal_menu_style = self.menu_bar.styleSheet()
        self._normal_status_style = self.status_bar.styleSheet()
        self._normal_window_style = self.styleSheet()
        self._normal_viewport_fill = self.entry_scroll_area.viewport().autoFillBackground()
        self._background_color = QColor()
        self._background_image = QPixmap()
        self._background_settings = AppearanceSettings()

        QMetaObject.connectSlotsByName(self)

        # NOTE: These are old attempts to allow for a translucent/acrylic
        # window effect. This may be attempted again in the future.
        # self.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
        # self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, False)
        # # self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        # self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # self.windowFX = WindowEffect()
        # self.windowFX.setAcrylicEffect(self.winId(), isEnableShadow=False)

    # region UI Setup Methods

    # region Menu Bar

    def setup_menu_bar(self):
        self.menu_bar = MainMenuBar(self)

        self.setMenuBar(self.menu_bar)
        self.menu_bar.setNativeMenuBar(True)
        self.addAction(self.menu_bar.increase_thumbnail_size_action)
        self.addAction(self.menu_bar.decrease_thumbnail_size_action)

    # endregion

    def setup_central_widget(self, driver: QtDriver):
        self.central_widget = QWidget(self)
        self.central_widget.setObjectName("central_widget")
        self.central_layout = QGridLayout(self.central_widget)
        self.central_layout.setObjectName("central_layout")

        self.setup_search_bar()
        self.setup_extra_input_bar()
        self.setup_content(driver)
        self.central_layout.setRowStretch(10, 1)
        self.central_layout.addWidget(LaceTrim(footer=True), 11, 0, 1, 1)
        self.setCentralWidget(self.central_widget)

    def setup_search_bar(self):
        """Sets up Nav Buttons, Search Field, Search Button."""
        self._search_bar = search_bar = AdaptiveToolbar("sakuraSearch")
        self.search_bar_layout = search_bar.leading
        self.search_bar_layout.setObjectName("search_bar_layout")

        self.back_button = QPushButton(self.central_widget)
        self.back_button.setObjectName("back_button")
        self.back_button.setMinimumSize(QSize(32, 32))
        self.back_button.setMaximumSize(QSize(32, 16777215))
        self.search_bar_layout.addWidget(self.back_button)

        self.forward_button = QPushButton(self.central_widget)
        self.forward_button.setIconSize(QSize(16, 16))
        self.forward_button.setObjectName("forward_button")
        self.forward_button.setMinimumSize(QSize(32, 32))
        self.forward_button.setMaximumSize(QSize(32, 16777215))
        self.search_bar_layout.addWidget(self.forward_button)
        self._minimal_nav_icons = tuple(
            QIcon(str(MINIMAL_BLACK_ASSETS / f"chevron-{direction}.svg"))
            for direction in ("left", "right")
        )
        self._apply_navigation_icons()

        self.search_field = SearchField(self.central_widget)
        self.search_field.setPlaceholderText(Translations["home.search_entries"])
        self.search_field.setObjectName("search_field")
        self.search_field.setMinimumSize(QSize(0, 32))
        self._search_glyph = self.search_field.addAction(
            QIcon(str(MINIMAL_BLACK_ASSETS / "search.svg")),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self._search_glyph.setVisible(minimal_black_enabled())
        self.search_field_completion_list = QStringListModel()
        self.search_field_completer = QCompleter(self.search_field_completion_list, self)
        self.search_field_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.search_field.setCompleter(self.search_field_completer)
        self.tag_search_completer = TagSearchCompleter(self)
        self.search_bar_layout.addWidget(self.search_field, stretch=1)

        self.exact_search_checkbox = QCheckBox(
            Translations["home.exact_search"], self.central_widget
        )
        self.exact_search_checkbox.setObjectName("exact_search_checkbox")
        self.exact_search_checkbox.setToolTip(Translations["home.exact_search.tooltip"])
        search_bar.trailing.addWidget(self.exact_search_checkbox)

        self.tag_search_checkbox = QCheckBox(Translations["home.tag_search"], self.central_widget)
        self.tag_search_checkbox.setObjectName("tag_search_checkbox")
        self.tag_search_checkbox.setToolTip(Translations["home.tag_search.tooltip"])
        search_bar.trailing.addWidget(self.tag_search_checkbox)

        self.search_button = QPushButton(Translations["home.search"], self.central_widget)
        self.search_button.setObjectName("search_button")
        self.search_button.setProperty("themePrimary", "true")
        self.search_button.setMinimumSize(QSize(0, 32))
        search_bar.trailing.addWidget(self.search_button)

        self.central_layout.addWidget(LaceTrim(), 2, 0, 1, 1)
        self.central_layout.addWidget(search_bar, 3, 0, 1, 1)
        self.tag_search_picker = TagSearchPicker(self.central_widget)
        self.tag_search_picker.hide()
        self.central_layout.addWidget(self.tag_search_picker, 4, 0, 1, 1)

    def setup_extra_input_bar(self):
        """Sets up inputs for sorting settings and thumbnail size."""
        self._filter_bar = filters = AdaptiveToolbar("sakuraFilters")
        self.extra_input_layout = filters.leading
        self.extra_input_layout.setObjectName("extra_input_layout")

        ## Show hidden entries checkbox
        self.show_hidden_entries_widget = QWidget()
        self.show_hidden_entries_layout = QHBoxLayout(self.show_hidden_entries_widget)
        self.show_hidden_entries_layout.setStretch(1, 1)
        self.show_hidden_entries_layout.setContentsMargins(0, 0, 0, 0)
        self.show_hidden_entries_layout.setSpacing(6)
        self.show_hidden_entries_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self.show_hidden_entries_title = QLabel(Translations["home.show_hidden_entries"])
        self.show_hidden_entries_checkbox = QCheckBox()
        self.show_hidden_entries_checkbox.setObjectName("show_hidden_entries_checkbox")
        self.show_hidden_entries_checkbox.setFixedSize(22, 22)
        self.show_hidden_entries_checkbox.setStyleSheet(
            "" if shoujo_enabled() or minimal_black_enabled() else checkbox_style()
        )

        self.show_hidden_entries_checkbox.setChecked(False)  # Default: No

        self.show_hidden_entries_layout.addWidget(self.show_hidden_entries_checkbox)
        self.show_hidden_entries_layout.addWidget(self.show_hidden_entries_title)

        self.extra_input_layout.addWidget(self.show_hidden_entries_widget)
        self.extra_input_layout.addStretch()

        ## Sorting Mode Dropdown
        self.sorting_mode_combobox = QComboBox(self.central_widget)
        self.sorting_mode_combobox.setObjectName("sorting_mode_combobox")
        for sort_mode in SortingModeEnum:
            self.sorting_mode_combobox.addItem(Translations[sort_mode.value], sort_mode)
        filters.trailing.addWidget(self.sorting_mode_combobox)

        ## Sorting Direction Dropdown
        self.sorting_direction_combobox = QComboBox(self.central_widget)
        self.sorting_direction_combobox.setObjectName("sorting_direction_combobox")
        self.sorting_direction_combobox.addItem(
            Translations["sorting.direction.ascending"], userData=True
        )
        self.sorting_direction_combobox.addItem(
            Translations["sorting.direction.descending"], userData=False
        )
        self.sorting_direction_combobox.setCurrentIndex(1)  # Default: Descending
        filters.trailing.addWidget(self.sorting_direction_combobox)

        ## Thumbnail Size placeholder
        self.thumb_size_combobox = QComboBox(self.central_widget)
        self.thumb_size_combobox.setObjectName("thumb_size_combobox")
        self.thumb_size_combobox.setPlaceholderText(Translations["home.thumbnail_size"])
        self.thumb_size_combobox.setCurrentText("")
        size_policy = QSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        size_policy.setHorizontalStretch(0)
        size_policy.setVerticalStretch(0)
        size_policy.setHeightForWidth(self.thumb_size_combobox.sizePolicy().hasHeightForWidth())
        self.thumb_size_combobox.setSizePolicy(size_policy)
        self.thumb_size_combobox.setMinimumWidth(128)
        self.thumb_size_combobox.setMaximumWidth(352)
        filters.trailing.addWidget(self.thumb_size_combobox)
        for key, pixels in MainWindow.THUMB_SIZES:
            self.thumb_size_combobox.addItem(Translations[key], pixels)
        thumb_size = self._ui_cache.value(AppCacheItems.THUMBNAIL_SIZE, 128, type=int)
        index = self.thumb_size_combobox.findData(thumb_size)
        self.thumb_size_combobox.setCurrentIndex(
            index if index >= 0 else self.thumb_size_combobox.findData(128)
        )
        self.thumb_size_combobox.currentIndexChanged.connect(self._remember_thumbnail_size)

        self.central_layout.addWidget(filters, 5, 0, 1, 1)

    def setup_content(self, driver: QtDriver):
        self.content_layout = QHBoxLayout()
        self.content_layout.setObjectName("content_layout")

        self.content_splitter = InspectorSplitter(self._ui_cache)
        self.content_splitter.setObjectName("content_splitter")
        self.content_splitter.setHandleWidth(12)

        self.setup_entry_list(driver)
        self.setup_preview_panel(driver)

        self.content_splitter.setStretchFactor(0, 1)
        self.content_layout.addWidget(self.content_splitter)

        self.central_layout.addLayout(self.content_layout, 10, 0, 1, 1)

    def setup_entry_list(self, driver: QtDriver):
        self.entry_list_container = QWidget()
        self.entry_list_container.setObjectName("sakuraEntryPanel")
        self.entry_list_layout = QVBoxLayout(self.entry_list_container)
        self.entry_list_layout.setSpacing(0)

        self.entry_scroll_area = QScrollArea()
        self.entry_scroll_area.setObjectName("entry_scroll_area")
        self.entry_scroll_area.setFocusPolicy(Qt.FocusPolicy.WheelFocus)
        self.entry_scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.entry_scroll_area.setFrameShadow(QFrame.Shadow.Plain)
        self.entry_scroll_area.setWidgetResizable(True)
        self.entry_scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._update_entry_scroll_area_minimum_width()
        self.entry_scroll_area.verticalScrollBar().valueChanged.connect(
            lambda value: self.thumb_layout.update()
        )

        self.thumb_grid = QWidget()
        self.thumb_grid.setObjectName("thumb_grid")
        self.thumb_layout = ThumbGridLayout(driver, self.entry_scroll_area)
        self.thumb_layout.setSpacing(min(self.thumb_size // 10, 12))
        self.thumb_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_grid.setLayout(self.thumb_layout)
        self.entry_scroll_area.setWidget(self.thumb_grid)
        self.thumb_grid.setAutoFillBackground(False)

        self.entry_list_layout.addWidget(self.entry_scroll_area)

        self.landing_widget = LandingWidget(driver, self.devicePixelRatio())
        self.entry_list_layout.addWidget(self.landing_widget)

        self.pagination = Pagination(page_size=driver.settings.search_page_size)
        self.pagination.setObjectName("sakuraPagination")
        self.pagination.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.entry_list_layout.addWidget(self.pagination)
        self.content_splitter.addWidget(self.entry_list_container)

    def setup_preview_panel(self, driver: QtDriver):
        self.preview_panel = Inspector(driver)
        self.content_splitter.addWidget(self.preview_panel)

    def _remember_thumbnail_size(self, index: int) -> None:
        if index >= 0:
            self._ui_cache.setValue(AppCacheItems.THUMBNAIL_SIZE, self.thumb_size)
            self._update_entry_scroll_area_minimum_width()

    def _update_entry_scroll_area_minimum_width(self) -> None:
        scrollbar_width = self.entry_scroll_area.verticalScrollBar().sizeHint().width()
        self.entry_scroll_area.setMinimumWidth(self.thumb_size + scrollbar_width)

    def set_window_background(
        self, color: QColor, image: QPixmap, *, settings: AppearanceSettings | None = None
    ) -> None:
        self._background_color = color
        self._background_image = image
        if settings is not None:
            self._background_settings = settings
        themed = shoujo_enabled() or minimal_black_enabled()
        active = color.isValid() or not image.isNull()
        opacity = self._background_settings.ui_background_opacity
        custom_surfaces = active and opacity < 100
        self.setProperty("backgroundSurfaceOpacity", opacity if custom_surfaces else None)
        body, menu, status = (
            window_surface_styles(self, opacity) if custom_surfaces else ("", "", "")
        )
        for widget, sheet in (
            (self, self._normal_window_style + body),
            (self.menu_bar, self._normal_menu_style + menu),
            (self.status_bar, self._normal_status_style + status),
        ):
            if widget.styleSheet() != sheet:
                widget.setStyleSheet(sheet)
        self.entry_scroll_area.viewport().setAutoFillBackground(
            not (custom_surfaces or themed) and self._normal_viewport_fill
        )
        margins = (5, 3, 5, 3) if sakura_style() else (0, 0, 0, 0)
        self._search_bar.layout().setContentsMargins(*margins)
        self._filter_bar.layout().setContentsMargins(*margins)
        self.entry_list_layout.setContentsMargins(*margins)
        self.pagination.layout().setContentsMargins(*(margins if sakura_style() else (0, 6, 0, 0)))
        self._update_entry_scroll_area_minimum_width()
        self.preview_panel.layout().refresh_surface_styles()
        self.update()
        self.entry_scroll_area.viewport().update()

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        active = self._background_color.isValid() or not self._background_image.isNull()
        custom_surfaces = active and self._background_settings.ui_background_opacity < 100
        opacity = 100
        if active:
            veil = background_veil(self, self._background_settings.background_veil_strength)
            draw_window_background(self, self._background_color, self._background_image, veil)

        if custom_surfaces:
            opacity = content_background_opacity(self._background_settings.ui_background_opacity)
        if not (custom_surfaces or shoujo_enabled()):
            return
        painter = QPainter(self)
        sakura = sakura_style()
        if self.entry_scroll_area.isVisible() and (custom_surfaces or sakura):
            viewport = self.entry_scroll_area.viewport()
            origin = viewport.mapTo(self, viewport.rect().topLeft())
            bounds = QRectF(origin.x(), origin.y(), viewport.width(), viewport.height())
            if sakura:
                draw_screentone(painter, self, bounds, surface_opacity=opacity)
            else:
                painter.fillRect(bounds, background_surface(self.palette().base().color(), opacity))
        if shoujo_enabled() and not sakura:
            draw_screentone(painter, self, QRectF(self.rect()))
        painter.end()

    def refresh_interface_theme(self) -> None:
        self._apply_navigation_icons()
        self._search_glyph.setVisible(minimal_black_enabled())
        self.show_hidden_entries_checkbox.setStyleSheet(
            "" if shoujo_enabled() or minimal_black_enabled() else checkbox_style()
        )
        self.set_window_background(self._background_color, self._background_image)

    def _apply_navigation_icons(self) -> None:
        if minimal_black_enabled():
            self.back_button.setIcon(self._minimal_nav_icons[0])
            self.forward_button.setIcon(self._minimal_nav_icons[1])
            return
        for button, arrow in (
            (self.back_button, self.rm.bxs_left_arrow),
            (self.forward_button, self.rm.bxs_right_arrow),
        ):
            icon = auto_theme_overlay(arrow, use_alpha=False)
            button.setIcon(QPixmap.fromImage(ImageQt.ImageQt(icon)))

    def setup_status_bar(self):
        # BUG: Clicking the status bar does not count as losing focus on other widgets
        # (for example, the "Add Tag" line edit). Can this be fixed?
        self.status_bar = QStatusBar(self)
        self.status_bar.setObjectName("status_bar")
        status_bar_size_policy = QSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        status_bar_size_policy.setHorizontalStretch(0)
        status_bar_size_policy.setVerticalStretch(0)
        status_bar_size_policy.setHeightForWidth(self.status_bar.sizePolicy().hasHeightForWidth())
        self.status_bar.setSizePolicy(status_bar_size_policy)
        self.status_bar.setSizeGripEnabled(False)
        self.setStatusBar(self.status_bar)

    # endregion

    def toggle_landing_page(self, enabled: bool):
        for widget in (
            self.search_field,
            self.search_button,
            self.exact_search_checkbox,
            self.tag_search_checkbox,
            self.back_button,
            self.forward_button,
            self.sorting_mode_combobox,
            self.sorting_direction_combobox,
            self.show_hidden_entries_checkbox,
        ):
            widget.setEnabled(not enabled)
        self.setAcceptDrops(not enabled)
        if enabled:
            self.entry_scroll_area.setHidden(True)
            self.landing_widget.setHidden(False)
        else:
            self.landing_widget.setHidden(True)
            self.landing_widget.set_status_label("")
            self.entry_scroll_area.setHidden(False)

    def set_sorting(self, mode: SortingModeEnum, *, ascending: bool) -> None:
        """Reflect a loaded browsing state without queuing another pair of searches."""
        with (
            QtCore.QSignalBlocker(self.sorting_mode_combobox),
            QtCore.QSignalBlocker(self.sorting_direction_combobox),
        ):
            self.sorting_mode_combobox.setCurrentIndex(list(SortingModeEnum).index(mode))
            self.sorting_direction_combobox.setCurrentIndex(0 if ascending else 1)

    @property
    def sorting_mode(self) -> SortingModeEnum:
        """What to sort by."""
        return self.sorting_mode_combobox.currentData()

    @property
    def sorting_direction(self) -> bool:
        """Whether to Sort the results in ascending order."""
        return self.sorting_direction_combobox.currentData()

    @property
    def thumb_size(self) -> int:
        return self.thumb_size_combobox.currentData()

    @property
    def show_hidden_entries(self) -> bool:
        """Whether to show entries tagged with hidden tags."""
        return self.show_hidden_entries_checkbox.isChecked()

    @override
    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.menu_bar.clear_select_action.trigger()
        return super().keyPressEvent(event)
