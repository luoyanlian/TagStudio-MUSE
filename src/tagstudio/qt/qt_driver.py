# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


# SIGTERM handling based on the implementation by Virgil Dupras for dupeGuru:
# https://github.com/arsenetar/dupeguru/blob/master/run.py#L71


"""A Qt driver for TagStudio."""

import ctypes
import os
import platform
import sys
import time
from argparse import Namespace
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import TYPE_CHECKING, TypeVar

import semver
import structlog
from humanfriendly import format_timespan  # pyright: ignore[reportUnknownVariableType]
from PySide6.QtCore import (
    QLibraryInfo,
    QLocale,
    QObject,
    Qt,
    QThread,
    QTimer,
    QTranslator,
    Signal,
)
from PySide6.QtGui import (
    QActionGroup,
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFontDatabase,
    QGuiApplication,
    QIcon,
    QMouseEvent,
    QPalette,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

import tagstudio.qt.resources_rc  # noqa: F401  # pyright: ignore[reportUnusedImport]
from tagstudio.core.constants import (
    BUILD_TYPE,
    FORK_VERSION,
    PRODUCT_NAME,
    SYSTEM_TAG_IDS,
    TAG_ARCHIVED,
    TAG_FAVORITE,
    TS_FOLDER_NAME,
    VERSION,
)
from tagstudio.core.driver import DriverMixin
from tagstudio.core.enums import AppCacheItems, MacroID, ShowFilepathOption
from tagstudio.core.library.alchemy.constants import JSON_FILENAME, SQL_FILENAME
from tagstudio.core.library.alchemy.enums import BrowsingState
from tagstudio.core.library.alchemy.library import Library, OpenLibraryResult
from tagstudio.core.library.alchemy.models import Entry
from tagstudio.core.library.folder_tags import FolderTagError, FolderTagScope
from tagstudio.core.library.ignore import Ignore
from tagstudio.core.library.refresh import RefreshTracker
from tagstudio.core.library.registry import LibraryRecord, LibraryRegistry
from tagstudio.core.portable_update import finalize_portable_update, prepare_portable_update
from tagstudio.core.query_lang.exact import exact_tag_names, tag_search_edit, toggle_search_tag
from tagstudio.core.query_lang.util import ParsingError
from tagstudio.core.utils.ffmpeg_status import FfmpegStatus, FfprobeStatus
from tagstudio.core.utils.module_status import ModuleStatus
from tagstudio.core.utils.ripgrep_status import RipgrepStatus
from tagstudio.core.utils.types import unwrap
from tagstudio.i18n.platform_strings import trash_term
from tagstudio.i18n.translations import Translations, resolve_language
from tagstudio.previews.music_metadata import MUSIC_SUFFIXES
from tagstudio.qt.app_settings import (
    DEFAULT_GLOBAL_SETTINGS_PATH,
    AppSettings,
    InterfaceTheme,
    SearchPageSize,
    Theme,
)
from tagstudio.qt.appearance import CUSTOM_BACKGROUND_ENABLED, AppearanceDialog, read_background
from tagstudio.qt.cache_manager import CacheManager
from tagstudio.qt.controllers.changelog_modal import ChangelogModal
from tagstudio.qt.controllers.connection_issues import ConnectionIssues
from tagstudio.qt.controllers.edit_tag_panel import EditTagPanel
from tagstudio.qt.controllers.field_template_search_panel import FieldTemplateSearchPanel
from tagstudio.qt.controllers.file_rules_dialog import confirm
from tagstudio.qt.controllers.folder_tags import FolderTagWindow
from tagstudio.qt.controllers.library_browsing import (
    BackgroundBrowsing,
    BrowsingPage,
    query_browsing_page,
)
from tagstudio.qt.controllers.library_info_window import LibraryInfoWindow
from tagstudio.qt.controllers.library_management import LibraryManagement
from tagstudio.qt.controllers.loading_progress import LoadingProgress, LoadingStep
from tagstudio.qt.controllers.main_window import MainWindow
from tagstudio.qt.controllers.managed_libraries import ManagedLibraries
from tagstudio.qt.controllers.modal import Modal
from tagstudio.qt.controllers.remove_tags_dialog import RemoveTagsDialog
from tagstudio.qt.controllers.startup_library import (
    PreparedLibrary,
    StartupLibraryLoad,
    StartupLibraryResult,
    indexing_step,
)
from tagstudio.qt.controllers.tag_search_panel import TagSearchPanel
from tagstudio.qt.file_icon_renderer import FILE_ICON_STYLES, FileIconRenderer
from tagstudio.qt.file_icon_settings import FileIconSettings, FileIconStore
from tagstudio.qt.mixed.about_modal import AboutModal
from tagstudio.qt.mixed.drop_import_modal import DropImportModal
from tagstudio.qt.mixed.fix_dupe_files import FixDupeFilesModal
from tagstudio.qt.mixed.fix_unlinked import FixUnlinkedEntriesModal
from tagstudio.qt.mixed.item_thumb import BadgeType
from tagstudio.qt.mixed.migration_modal import JsonMigrationModal
from tagstudio.qt.mixed.settings_panel import SettingsPanel
from tagstudio.qt.mixed.tag_color_manager import TagColorManager
from tagstudio.qt.music_cards import MusicCardPreferenceDialog
from tagstudio.qt.portable_config import (
    decode_library_path,
    encode_library_path,
    open_config_files,
    read_portable_settings,
)
from tagstudio.qt.qt_file_renderer import QtFileRenderer
from tagstudio.qt.resource_manager import ResourceManager
from tagstudio.qt.themes import ThemeController
from tagstudio.qt.utils.file_deleter import delete_file
from tagstudio.qt.utils.file_opener import open_file
from tagstudio.qt.utils.thumbnail_queue import discard_thumbnail_jobs
from tagstudio.qt.views.search_panel_view import SearchPanelView
from tagstudio.qt.views.styles.palette import ColorType, Palette, UiColor, get_ui_color
from tagstudio.qt.views.styles.stylesheets import header
from tagstudio.qt.views.thumb_button import StaticPreviewButton

if TYPE_CHECKING:
    from tagstudio.qt.controllers.live_library_index import LibraryWatch, LiveLibraryIndex

BADGE_TAGS = {
    BadgeType.FAVORITE: TAG_FAVORITE,
    BadgeType.ARCHIVED: TAG_ARCHIVED,
}


# SIGQUIT is not defined on Windows
if sys.platform == "win32":
    from signal import SIGINT, SIGTERM, signal

    SIGQUIT = SIGTERM  # pyright: ignore
else:
    from signal import SIGINT, SIGQUIT, SIGTERM, signal  # pyright: ignore

logger = structlog.get_logger(__name__)


def clamp(value, lower_bound, upper_bound):
    return max(lower_bound, min(upper_bound, value))


class Consumer(QThread):
    MARKER_QUIT = "MARKER_QUIT"

    def __init__(self, queue) -> None:
        self.queue = queue
        QThread.__init__(self)

    def run(self):
        while True:
            job = self.queue.get()
            try:
                if job == self.MARKER_QUIT:
                    break
                job[0](*job[1])
            except RuntimeError:
                pass
            except Exception:
                logger.exception("Thumbnail worker could not finish a job")
            finally:
                self.queue.task_done()


T = TypeVar("T")


# Ex. User visits | A ->[B]     |
#                 | A    B ->[C]|
#                 | A   [B]<- C |
#                 |[A]<- B    C |  Previous routes still exist
#                 | A ->[D]     |  Stack is cut from [:A] on new route
class History[T]:
    __history: list[T]
    __index: int = 0

    def __init__(self, initial_value: T):
        self.__history = [initial_value]
        super().__init__()

    def erase_future(self) -> None:
        self.__history = self.__history[: self.__index + 1]

    def push(self, value: T) -> None:
        self.erase_future()
        self.__history.append(value)
        self.__index = len(self.__history) - 1

    def replace_current(self, value: T) -> None:
        self.__history[self.__index] = value

    def move(self, delta: int):
        self.__index = clamp(self.__index + delta, 0, len(self.__history) - 1)

    @property
    def current(self) -> T:
        return self.__history[self.__index]


class QtDriver(DriverMixin, QObject):
    """A Qt GUI frontend driver for TagStudio."""

    SIGTERM = Signal()

    # TODO: If these signals are removed from the base QtDriver, we can probably get rid of the
    # QObject multiple inheritance and make DriverMixin a proper BaseDriver class.
    favorite_updated = Signal(bool)
    archived_updated = Signal(bool)

    tag_manager: Modal | None = None
    color_manager_panel: TagColorManager | None = None
    field_template_manager: Modal | None = None
    add_tag_modal: Modal | None = None
    add_field_modal: Modal | None = None
    folders_modal: FolderTagWindow | None = None
    about_modal: AboutModal
    unlinked_modal: FixUnlinkedEntriesModal
    dupe_modal: FixDupeFilesModal
    library_info_window: LibraryInfoWindow

    applied_theme: Theme

    lib: Library
    cache_manager: CacheManager | None = None
    loading_progress: LoadingProgress | None = None

    browsing_history: History[BrowsingState]

    def __init__(self, args: Namespace):
        super().__init__()
        # prevent recursive badges update when multiple items selected
        self.badge_update_lock = False
        self.lib = Library()
        self._live_index: LiveLibraryIndex | None = None
        self._manual_scan_token: object | None = None
        self._manual_scan_workers: dict[Thread, Path] = {}
        self._folder_macro_workers: dict[Thread, Path] = {}
        self._retired_library_caches: list[tuple[Path, CacheManager]] = []
        self._management_rescan = False
        self._startup_load: StartupLibraryLoad | None = None
        self._cache_maintenance: Future[int] | None = None
        self._pause_cache_previews = False
        self._after_cache_maintenance: Callable[[], None] | None = None
        self._after_startup_open: Callable[[], None] | None = None
        self._management = LibraryManagement(self)
        self.connections = ConnectionIssues(self)
        self._music_card_prompt: MusicCardPreferenceDialog | None = None
        self._music_card_prompted = False
        self._music_card_timer = QTimer(self)
        self._music_card_timer.setSingleShot(True)
        self._music_card_timer.timeout.connect(self._ask_music_card_preference)
        self.rm: ResourceManager = ResourceManager()
        self.args = args
        self.frame_content: list[int] = []  # List of Entry IDs for the current query
        self._search_groups: dict[int, int] = {}
        self._search_matched_tags: dict[int, tuple[str, ...]] = {}
        self._browsing_queries = BackgroundBrowsing(self)
        self._largest_result_count = 0
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._update_live_search)
        self._selected: OrderedDict[int, None] = OrderedDict()
        self.pages_count = 0

        self.scrollbar_pos = 0
        self.spacing = None

        # self.buffer = {}
        self.thumb_job_queue: Queue = Queue()
        self.thumb_cache_queue: Queue = Queue()
        self.thumb_shell_queue: Queue = Queue()
        self.thumb_threads: list[Consumer] = []

        self.SIGTERM.connect(self.handle_sigterm)

        config = open_config_files(
            DEFAULT_GLOBAL_SETTINGS_PATH, self.args.settings_file, self.args.cache_file
        )
        self.portable_root = config.portable_root
        self.library_registry = LibraryRegistry(config.user_data_dir)
        self._prepared_update = None
        self.global_settings_path = config.settings_path
        if self.portable_root is not None and not self.args.settings_file:
            self.settings = read_portable_settings(self.global_settings_path)
        else:
            self.settings = AppSettings.read_settings(self.global_settings_path)
        self.applied_language_mode = self.settings.language
        Translations.change_language(resolve_language(self.applied_language_mode))
        self.branch: str = (" (" + Translations[BUILD_TYPE] + ")") if BUILD_TYPE else ""
        self.base_title: str = f"{PRODUCT_NAME} v{FORK_VERSION}{self.branch}"
        self.file_icon_store = FileIconStore(self.global_settings_path)
        self.file_icon_settings = self.file_icon_store.load()
        self.file_icons = FileIconRenderer(self.file_icon_store)
        if self.file_icon_settings.style not in FILE_ICON_STYLES:
            logger.warning(
                "Unknown file icon style; using the default", style=self.file_icon_settings.style
            )
        self._first_run_pending = not self.settings.has_saved_profile
        if self.portable_root is None:
            self._first_run_pending &= not (
                self.file_icon_store.has_saved_profile
                or config.ui_cache.contains(AppCacheItems.LAST_VERSION_OPENED)
            )
        self.applied_theme = self.settings.theme

        self.__reset_navigation()

        self.cached_values = config.ui_cache
        logger.info("[Cache] Using Cache File", path=self.cached_values.fileName())

    @property
    def selected(self) -> list[int]:
        return list(self._selected.keys())

    @property
    def last_selected(self) -> int | None:
        if len(self._selected) == 0:
            return None
        return reversed(self._selected).__next__()

    def __reset_navigation(self) -> None:
        self._finish_search_edit()
        self.browsing_history = History(self._default_browsing_state())

    def _default_browsing_state(self) -> BrowsingState:
        # Use with_sorting_mode so a user-selected Random default also gets a seed.
        return BrowsingState(ascending=self.settings.default_sorting_ascending).with_sorting_mode(
            self.settings.default_sorting_mode
        )

    def apply_default_sorting(self) -> None:
        defaults = self._default_browsing_state()
        self.main_window.set_sorting(defaults.sorting_mode, ascending=defaults.ascending)
        if self.lib.library_dir is None:
            self.browsing_history.replace_current(defaults)
            return
        self.update_browsing_state(
            replace(
                self.browsing_history.current,
                sorting_mode=defaults.sorting_mode,
                random_seed=defaults.random_seed,
                ascending=defaults.ascending,
                page_index=0,
                page_positions={},
            )
        )

    def init_workers(self):
        """Init workers for rendering thumbnails."""
        if not self.thumb_threads:
            cores = os.cpu_count() or 1
            for name, queue, count in (
                ("ThumbCache", self.thumb_cache_queue, 2 if cores >= 4 else 1),
                ("ThumbShellCache", self.thumb_shell_queue, 1),
                ("ThumbRenderer", self.thumb_job_queue, 2 if cores >= 4 else 1),
            ):
                for i in range(count):
                    thread = Consumer(queue)
                    thread.setObjectName(f"{name}_{i}")
                    self.thumb_threads.append(thread)
                    thread.start()

    def open_library_from_dialog(self):
        dir = QFileDialog.getExistingDirectory(
            parent=self.main_window,
            caption=Translations["window.title.open_create_library"],
            dir=str(Path.home()),
            options=QFileDialog.Option.ShowDirsOnly,
        )
        if dir:
            self.managed_libraries.open_resource(Path(dir))

    @property
    def managed_libraries(self) -> ManagedLibraries:
        return ManagedLibraries(self)

    def open_managed_library(self, record: LibraryRecord) -> None:
        if not record.connected or not self.library_registry.is_accessible(record):
            self._show_library_load_error(
                record.resource_root,
                OpenLibraryResult(
                    success=False,
                    error_title=Translations["menu.file.missing_library.title"],
                ),
                startup=False,
            )
            return
        self.open_library(
            record.resource_root,
            allow_creation=False,
            management_dir=self.library_registry.management_dir(record),
        )

    def signal_handler(self, sig, frame):
        if sig in (SIGINT, SIGTERM, SIGQUIT):
            self.SIGTERM.emit()

    def setup_signals(self):
        signal(SIGINT, self.signal_handler)
        signal(SIGTERM, self.signal_handler)
        signal(SIGQUIT, self.signal_handler)

    def _install_qt_locale(self) -> None:
        language = {"zh_Hans": "zh_CN", "zh_Hant": "zh_TW"}.get(
            Translations.current_language, Translations.current_language
        )
        translator = QTranslator(self.app)
        path = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        if translator.load(QLocale(language), "qtbase", "_", path):
            self.app.installTranslator(translator)

    def start(self) -> None:
        """Launch the main Qt window."""
        application_args = list(sys.argv)
        if self.settings.theme == Theme.SYSTEM and platform.system() == "Windows":
            application_args += ["-platform", "windows:darkmode=2"]
        self.app = QApplication(application_args)
        if not self.app.property("tagstudioFusionConfigured"):
            if self.app.style().objectName().casefold() != "fusion":
                self.app.setStyle("Fusion")
            self.app.setProperty("tagstudioFusionConfigured", "true")
        self._install_qt_locale()
        if os.name == "nt":
            appid = "cyanvoxel.tagstudio.9"
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(appid)

        pal: QPalette = self.app.palette()
        # BUG: Changing the palette in any way here seems to affect the accent colors of certain
        # widgets, like QLineEdit focused borders and QComboBox highlighted items and borders.
        # Need to figure out the cause of this.
        if (
            platform.system() == "Darwin" or platform.system() == "Windows"
        ) and QGuiApplication.styleHints().colorScheme() is Qt.ColorScheme.Dark:
            pal.setColor(QPalette.ColorGroup.Normal, QPalette.ColorRole.Window, QColor("#1e1e1e"))
            pal.setColor(QPalette.ColorGroup.Normal, QPalette.ColorRole.Button, QColor("#1e1e1e"))
            pal.setColor(
                QPalette.ColorGroup.Inactive, QPalette.ColorRole.ToolTipBase, QColor("#1e1e1e")
            )
            pal.setColor(
                QPalette.ColorGroup.Inactive, QPalette.ColorRole.ToolTipText, QColor("#FFFFFF")
            )
            pal.setColor(QPalette.ColorGroup.Inactive, QPalette.ColorRole.Window, QColor("#232323"))
            pal.setColor(QPalette.ColorGroup.Inactive, QPalette.ColorRole.Button, QColor("#232323"))
            pal.setColor(
                QPalette.ColorGroup.Inactive, QPalette.ColorRole.ButtonText, QColor("#666666")
            )
        # BUG: PySide isn't properly setting the link colors on Windows, so this is a fallback.
        if platform.system() == "Windows":
            pal.setColor(
                QPalette.ColorGroup.Normal,
                QPalette.ColorRole.Link,
                QColor.fromString(get_ui_color(ColorType.PRIMARY, UiColor.BLUE)),
            )
        Palette.set_palette(pal)
        self.app.setPalette(pal)
        self.app.setWindowIcon(QIcon(str(self.rm.get_path("icon"))))
        self.theme_controller = ThemeController(self.app)
        self.theme_controller.apply(
            self.settings.interface_theme,
            self.settings.appearance,
            classic_mode=self.settings.theme,
        )

        # Handle OS signals
        self.setup_signals()
        # allow to process input from console, eg. SIGTERM
        timer = QTimer()
        timer.start(500)
        timer.timeout.connect(lambda: None)

        # self.main_window = loader.load(home_path)
        self.main_window = MainWindow(self)
        self.loading_progress = LoadingProgress(self.main_window.central_widget)
        self.main_window.central_layout.addWidget(self.loading_progress, 9, 0, 1, 1)
        self.main_window.menu_bar.ignore_modal_action.triggered.connect(self.management.edit_rules)
        self.apply_appearance()
        self.main_window.setWindowTitle(self.base_title)
        self.main_window.mousePressEvent = self.mouse_navigation
        self.main_window.dragEnterEvent = self.drag_enter_event
        self.main_window.dragMoveEvent = self.drag_move_event
        self.main_window.dropEvent = self.drop_event

        self.app.setApplicationName("tagstudio")
        # The Windows Qt backend appends applicationDisplayName to every frame title.
        self.app.setApplicationDisplayName("" if os.name == "nt" else PRODUCT_NAME)
        if platform.system() not in ("Darwin", "Windows"):
            self.app.setDesktopFileName("tagstudio")

        tsp_view = SearchPanelView(
            placeholder_text=Translations["home.search_tags"],
            create_text=Translations["tag.create"],
            is_chooser=False,
        )
        tsp = TagSearchPanel(self.lib, is_chooser=False, view=tsp_view)
        tsp.search_for_tag.connect(self.search_for_tag_callback)
        self.tag_manager = Modal(tsp, Translations["tag_manager.title"])
        self.tag_manager.done.connect(
            lambda checked=False: self.main_window.preview_panel.set_selection(
                self.selected, update_preview=False
            )
        )

        # Initialize the Color Group Manager panel
        self.color_manager_panel = TagColorManager(self)

        # Initialize the Field Template Manager panel
        self.field_template_manager = Modal(
            content_widget=FieldTemplateSearchPanel(
                self.lib,
                is_chooser=False,
                view=SearchPanelView(Translations["home.search_field_templates"], is_chooser=False),
            ),
            title=Translations["field_template_manager.title"],
            is_savable=False,
        )
        self.field_template_manager.done.connect(
            lambda checked=False: self.main_window.preview_panel.set_selection(
                self.selected, update_preview=False
            )
        )

        # TODO: Remove/replace this with a suite of persistently visible tagging panels, including
        # tag search. These will be docked on the left-hand side of the main window.

        # Initialize the "Add Tag" panel
        add_tag_tsp_view = SearchPanelView(placeholder_text=Translations["home.search_tags"])
        add_tag_tsp = TagSearchPanel(self.lib, view=add_tag_tsp_view, allow_create=False)
        add_tag_tsp.search_for_tag.connect(self.search_for_tag_callback)
        self.add_tag_modal = Modal(add_tag_tsp, Translations["tags.apply_existing"])
        add_tag_tsp.item_chosen.connect(
            lambda chosen_tag: (
                self.add_tags_to_selected_callback([chosen_tag]),
                self.main_window.preview_panel.set_selection(self.selected, update_preview=False),
            )
        )

        # region Menu Bar

        # region File Menu ============================================================
        # Open/Create Library
        self.main_window.menu_bar.open_library_action.triggered.connect(
            self.open_library_from_dialog
        )

        # Open Recent
        self.update_recent_lib_menu()

        # Save Library Backup
        self.main_window.menu_bar.save_library_backup_action.triggered.connect(
            lambda: self.call_if_library_open(self.backup_library)
        )

        # Settings
        self.main_window.menu_bar.settings_action.triggered.connect(self.open_settings_modal)
        self.main_window.menu_bar.appearance_action.triggered.connect(self.open_appearance_dialog)
        self.main_window.menu_bar.file_icon_settings_action.triggered.connect(
            lambda: self.open_file_icon_settings()
        )
        self._setup_theme_menu()

        # Reopen Library on Start
        self.main_window.menu_bar.open_on_start_action.setChecked(
            self.settings.open_last_loaded_on_startup
        )

        def set_open_last_loaded_on_startup(checked: bool):
            self.settings.open_last_loaded_on_startup = checked
            self.settings.save()

        self.main_window.menu_bar.open_on_start_action.triggered.connect(
            set_open_last_loaded_on_startup
        )

        # Refresh Directories
        self.main_window.menu_bar.refresh_dir_action.triggered.connect(
            lambda: self.call_if_library_open(self.add_new_files_callback)
        )

        # Close Library
        self.main_window.menu_bar.close_library_action.triggered.connect(self.close_library)
        self.main_window.menu_bar.manage_libraries_action.triggered.connect(
            lambda: self.managed_libraries.show()
        )
        self.main_window.menu_bar.rename_library_action.triggered.connect(
            self.rename_current_library
        )

        # endregion

        # region Edit Menu ============================================================
        self.main_window.menu_bar.new_tag_action.triggered.connect(
            lambda: self.add_tag_action_callback()
        )

        self.main_window.menu_bar.select_all_action.triggered.connect(
            self.select_all_action_callback
        )

        self.main_window.menu_bar.select_inverse_action.triggered.connect(
            self.select_inverse_action_callback
        )

        self.main_window.menu_bar.clear_select_action.triggered.connect(
            self.clear_select_action_callback
        )

        self.copy_buffer: dict = {"fields": [], "tags": []}

        self.main_window.menu_bar.copy_fields_action.triggered.connect(
            self.copy_fields_action_callback
        )

        self.main_window.menu_bar.paste_fields_action.triggered.connect(
            self.paste_fields_action_callback
        )

        self.main_window.menu_bar.add_tag_to_selected_action.triggered.connect(
            lambda: self.open_existing_tag_picker()
        )
        self.main_window.menu_bar.remove_tags_from_selected_action.triggered.connect(
            self.open_remove_tags_dialog
        )

        self.main_window.menu_bar.delete_file_action.triggered.connect(
            lambda f="": self.delete_files_callback(f)
        )

        self.main_window.menu_bar.tag_manager_action.triggered.connect(self.tag_manager.show)

        self.main_window.menu_bar.color_manager_action.triggered.connect(
            self.color_manager_panel.show
        )

        self.main_window.menu_bar.field_template_manager_action.triggered.connect(
            self.field_template_manager.show
        )

        # endregion

        # region View Menu ============================================================

        def create_library_info_window():
            if not hasattr(self, "library_info_window"):
                self.library_info_window = LibraryInfoWindow(self.lib, self)
            self.library_info_window.show()

        self.main_window.menu_bar.library_info_action.triggered.connect(create_library_info_window)

        def on_show_filenames_action(checked: bool):
            self.settings.show_filenames_in_grid = checked
            self.settings.save()
            self.show_grid_filenames(checked)

        self.main_window.menu_bar.show_filenames_action.triggered.connect(on_show_filenames_action)
        self.main_window.menu_bar.show_filenames_action.setChecked(
            self.settings.show_filenames_in_grid
        )

        def on_decrease_thumbnail_size_action():
            new_val = self.main_window.thumb_size_combobox.currentIndex() + 1
            if not (new_val + 1) > len(self.main_window.THUMB_SIZES):
                self.main_window.thumb_size_combobox.setCurrentIndex(new_val)

        self.main_window.menu_bar.decrease_thumbnail_size_action.triggered.connect(
            on_decrease_thumbnail_size_action
        )

        def on_increase_thumbnail_size_action():
            new_val = self.main_window.thumb_size_combobox.currentIndex() - 1
            if not new_val < 0:
                self.main_window.thumb_size_combobox.setCurrentIndex(new_val)

        self.main_window.menu_bar.increase_thumbnail_size_action.triggered.connect(
            on_increase_thumbnail_size_action
        )

        # endregion

        # region Tools Menu ===========================================================

        def create_fix_unlinked_entries_modal():
            if not hasattr(self, "unlinked_modal"):
                self.unlinked_modal = FixUnlinkedEntriesModal(self.lib, self)
            self.unlinked_modal.show()

        self.main_window.menu_bar.fix_unlinked_entries_action.triggered.connect(
            create_fix_unlinked_entries_modal
        )

        def create_dupe_files_modal():
            if not hasattr(self, "dupe_modal"):
                self.dupe_modal = FixDupeFilesModal(self.lib, self)
            self.dupe_modal.show()

        self.main_window.menu_bar.fix_dupe_files_action.triggered.connect(create_dupe_files_modal)

        # endregion

        # region Macros Menu ==========================================================
        self.main_window.menu_bar.folders_to_tags_action.triggered.connect(
            self._show_folder_macros
        )
        self.management.rules_changed.connect(self._folder_macro_rules_changed)

        # endregion

        # region Help Menu ============================================================
        def create_about_modal():
            if not hasattr(self, "about_modal"):
                self.about_modal = AboutModal(self.global_settings_path)
            self.about_modal.show()

        self.main_window.menu_bar.about_action.triggered.connect(create_about_modal)
        self.main_window.menu_bar.changelog_action.triggered.connect(self.show_changelog)

        # endregion

        # endregion

        self.archived_updated.connect(
            lambda hidden: self.update_badges(
                {BadgeType.ARCHIVED: hidden}, origin_id=0, add_tags=False
            )
        )
        self.favorite_updated.connect(
            lambda hidden: self.update_badges(
                {BadgeType.FAVORITE: hidden}, origin_id=0, add_tags=False
            )
        )

        QFontDatabase.addApplicationFont(
            str(Path(__file__).parents[1] / "resources/qt/fonts/Oxanium-Bold.ttf")
        )

        show_changelog = False if self._first_run_pending else self._record_program_version()
        self.migration_modal: JsonMigrationModal | None = None
        self.init_library_window()
        QTimer.singleShot(0, self, partial(self._verify_portable_before_open, show_changelog))
        self.app.exec()
        self.shutdown()

    def _portable_update_task(self, operation: Callable, on_success: Callable) -> None:
        progress = unwrap(self.loading_progress)
        token = object()
        messages: Queue = Queue()
        progress.begin(token, LoadingStep(Translations["managed.update_check"]))

        def worker() -> None:
            try:
                result = operation(
                    progress=lambda task, done, total: messages.put(("step", (task, done, total)))
                )
                messages.put(("result", result))
            except Exception as error:
                messages.put(("error", error))

        timer = QTimer(self)

        def poll() -> None:
            while True:
                try:
                    kind, result = messages.get_nowait()
                except Empty:
                    return
                if kind == "step":
                    task, done, total = result
                    progress.report(
                        token,
                        LoadingStep(Translations[f"managed.update_{task}"], done or 0, total or 0),
                    )
                    continue
                timer.stop()
                timer.deleteLater()
                progress.finish(token)
                self.main_window.setEnabled(True)
                if kind == "error":
                    self._show_startup_error(
                        self.portable_root or Path.cwd(),
                        OpenLibraryResult(
                            success=False,
                            error_title=Translations["managed.update_error"],
                            error_description=str(result),
                        ),
                    )
                    return
                on_success(result)
                return

        self.main_window.setEnabled(False)
        timer.timeout.connect(poll)
        timer.start(30)
        Thread(target=worker, name="MUSE offline update verification").start()

    def _verify_portable_before_open(self, show_changelog: bool) -> None:
        if self.portable_root is None:
            self._personalize_before_open(show_changelog)
            return

        def ready(update) -> None:
            self._prepared_update = update
            self._personalize_before_open(show_changelog)

        self._portable_update_task(
            partial(prepare_portable_update, self.portable_root, self.library_registry.user_data),
            ready,
        )

    def _personalize_before_open(self, show_changelog: bool) -> None:
        if self._first_run_pending:
            from tagstudio.qt.controllers.first_run import FirstRunDialog

            dialog = FirstRunDialog(
                self.main_window, self.settings, self.file_icon_store,
                self.file_icon_settings, self.theme_controller,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.app.quit()
                return
            for name in AppSettings.model_fields:
                setattr(self.settings, name, getattr(dialog.settings, name))
            self.file_icon_settings = dialog.icon_settings
            self.apply_default_sorting()
            self.theme_controller.apply(
                self.settings.interface_theme, self.settings.appearance,
                classic_mode=self.settings.theme,
            )
            for action in self.main_window.menu_bar.theme_menu.actions():
                action.setChecked(action.data() == str(self.settings.interface_theme))
            self.apply_appearance()
            self._first_run_pending = False
            self._record_program_version()
        self._start_after_homepage(show_changelog)

    def _finish_portable_startup(self) -> None:
        update = self._prepared_update
        if update is None:
            return
        self._prepared_update = None

        def show_update_notes(notes: tuple[str, ...]) -> None:
            if notes:
                logger.info("Portable update preserved existing files", details=notes)
                self.main_window.status_bar.showMessage(
                    Translations["managed.update_kept_files"], 12000
                )

        self._portable_update_task(partial(finalize_portable_update, update), show_update_notes)

    def _start_after_homepage(self, show_changelog: bool) -> None:
        self.managed_libraries.retry_deletions()
        try:
            path = self._startup_library_path()
            record = (
                self.library_registry.find_by_root(path, include_disconnected=True)
                if path is not None and self.portable_root is not None
                else None
            )
        except (OSError, ValueError, KeyError) as error:
            title = Translations["managed.error"]
            self.main_window.landing_widget.set_status_label(f"{title}\n{error}")
            self.main_window.status_bar.showMessage(title)
            return
        if path is not None and self.lib.library_dir is None and self._startup_load is None:
            if self.portable_root is None:
                self._begin_startup_library(path, show_changelog=show_changelog)
                return
            if record is not None:
                if record.connected and self.library_registry.is_accessible(record):
                    self._begin_startup_library(
                        record.resource_root,
                        show_changelog=show_changelog,
                        management_dir=self.library_registry.management_dir(record),
                    )
                    return
                if record.connected:
                    self._show_startup_error(
                        path,
                        OpenLibraryResult(
                            success=False,
                            error_title=Translations["menu.file.missing_library.title"],
                        ),
                    )
                    return
            else:
                if not path.is_dir():
                    self._show_startup_error(
                        path,
                        OpenLibraryResult(
                            success=False,
                            error_title=Translations["menu.file.missing_library.title"],
                        ),
                    )
                    return
                if self.managed_libraries.open_resource(path, allow_new=bool(self.args.open)):
                    return
            self._finish_portable_startup()
            self._show_startup_notices(show_changelog)
        else:
            self._finish_portable_startup()
            self._show_startup_notices(show_changelog)

    def _show_startup_notices(self, show_changelog: bool) -> None:
        if show_changelog:
            self.show_changelog()
        if self.lib.library_dir is not None:
            self.main_window.search_field.setFocus()
        Thread(
            target=self.log_optional_modules, daemon=True, name="TagStudio local diagnostics"
        ).start()

    def _begin_startup_library(
        self,
        path: Path,
        *,
        show_changelog: bool,
        startup: bool = True,
        allow_creation: bool = False,
        migrate_json: bool = True,
        management_dir: Path | None = None,
    ) -> None:
        message = Translations.format(
            "splash.opening_library", library_path=self._library_name(path)
        )
        load = StartupLibraryLoad(
            unwrap(self.loading_progress),
            path,
            message,
            self.settings,
            self._initial_browsing_state(),
            allow_creation=allow_creation,
            management_dir=management_dir,
            watch_before_scan=(
                self.settings.scan_files_on_open
                and self.settings.watch_library
                and os.name == "nt"
                and not getattr(self.args, "ci", False)
            ),
        )
        load.finished.connect(
            partial(self._finish_startup_library, path, show_changelog, startup, migrate_json)
        )
        self._startup_load = load
        load.start()

    def _finish_startup_library(
        self,
        path: Path,
        show_changelog: bool,
        startup: bool,
        migrate_json: bool,
        result: StartupLibraryResult,
    ) -> None:
        load = unwrap(self._startup_load)
        self._startup_load = None
        pending_open = self._after_startup_open
        self._after_startup_open = None
        status = result.status
        prepared = result.prepared
        if pending_open is not None:
            load.dismiss()
            if prepared is not None:
                prepared.library.close()
                if prepared.watch is not None:
                    prepared.watch.close()
            pending_open()
        elif status.needs_json_migration and migrate_json:
            load.dismiss()
            path = status.library_path or path
            self._show_library_migration(
                path,
                lambda: QTimer.singleShot(
                    0,
                    self,
                    partial(
                        self._begin_startup_library,
                        path,
                        show_changelog=False,
                        startup=False,
                        migrate_json=False,
                    ),
                ),
            )
        elif prepared is None:
            load.dismiss()
            self._show_library_load_error(path, status, startup=startup)
        else:
            # Several panels hold this Library object. Transfer its file-backed engine after the
            # worker has finished and checked in all connections to the NullPool.
            self.lib.engine = prepared.library.engine
            self.lib.library_dir = prepared.library.library_dir
            self.lib.management_dir = prepared.library.management_dir
            self.lib.resource_root_identity = prepared.library.resource_root_identity
            self.cache_manager = prepared.cache_manager
            path = status.library_path or path
            try:
                self._init_library(path, status, startup=prepared)
                self._finish_portable_startup()
            except Exception as error:
                logger.exception("Could not display reopened library", path=path)
                self.close_library()
                self._show_library_load_error(
                    path,
                    OpenLibraryResult(
                        success=False,
                        error_description=f"{type(error).__name__}: {error}",
                    ),
                    startup=startup,
                )
            finally:
                if prepared.watch is not None:
                    prepared.watch.close()
                load.dismiss()
        if startup:
            self._show_startup_notices(show_changelog)

    def _show_library_load_error(
        self, path: Path, status: OpenLibraryResult, *, startup: bool
    ) -> None:
        if startup:
            self._show_startup_error(path, status)
        else:
            self.show_error_message(
                error_name=status.error_title
                or Translations["window.message.error_opening_library"],
                error_desc=status.error_description,
            )

    def _show_startup_error(self, path: Path, status: OpenLibraryResult) -> None:
        title = status.error_title or Translations["window.message.error_opening_library"]
        name = self._library_name(path)
        detail = status.error_description or Translations.format(
            "menu.file.missing_library.message", library=name
        )
        if name not in detail:
            detail = f"{name}\n{detail}"
        self.main_window.landing_widget.set_status_label(f"{title}\n{detail}")
        self.main_window.status_bar.showMessage(title)

    def _defer_open_during_startup(self, callback: Callable[[], None]) -> bool:
        if self._startup_load is None:
            return False
        self._after_startup_open = callback
        self._startup_load.cancel()
        return True

    def show_error_message(self, error_name: str, error_desc: str | None = None):
        self.main_window.status_bar.showMessage(error_name)
        self.main_window.landing_widget.set_status_label(error_name)
        msg_box = QMessageBox(self.main_window)
        msg_box.setIcon(QMessageBox.Icon.Critical)
        msg_box.setTextFormat(Qt.TextFormat.PlainText)
        msg_box.setText(error_name)
        if error_desc:
            msg_box.setInformativeText(error_desc)
        msg_box.setWindowTitle(Translations["window.title.error"])
        msg_box.addButton(Translations["generic.close"], QMessageBox.ButtonRole.AcceptRole)

        # Show the message box
        msg_box.exec()

    def init_library_window(self):
        # self._init_landing_page() # Taken care of inside the widget now

        # TODO: Put this into its own method that copies the font file(s) into memory
        # so the resource isn't being used, then store the specific size variations
        # in a global dict for methods to access for different DPIs.
        # adj_font_size = math.floor(12 * self.main_window.devicePixelRatio())

        self._connect_search_controls()

        # Sorting Dropdowns
        current = self.browsing_history.current
        self.main_window.set_sorting(current.sorting_mode, ascending=current.ascending)
        self.main_window.sorting_mode_combobox.currentIndexChanged.connect(
            self.sorting_mode_callback
        )

        self.main_window.sorting_direction_combobox.currentIndexChanged.connect(
            self.sorting_direction_callback
        )

        # Thumbnail Size ComboBox
        self.main_window.thumb_size_combobox.currentIndexChanged.connect(
            lambda: self.thumb_size_callback(self.main_window.thumb_size_combobox.currentIndex())
        )

        # Exclude hidden entries checkbox
        self.main_window.show_hidden_entries_checkbox.setChecked(False)  # Default: No
        self.main_window.show_hidden_entries_checkbox.stateChanged.connect(
            self.show_hidden_entries_callback
        )

        self.main_window.back_button.clicked.connect(lambda: self.navigation_callback(-1))
        self.main_window.forward_button.clicked.connect(lambda: self.navigation_callback(1))

        self.main_window.toggle_landing_page(enabled=True)
        self.main_window.show()
        self.main_window.activateWindow()
        self.main_window.landing_widget.animate_logo_in()

    def show_grid_filenames(self, value: bool):
        for thumb in self.main_window.thumb_layout._item_thumbs:
            thumb.set_filename_visibility(value)

    def call_if_library_open(self, func):
        """Check if loaded library has valid path before executing the button function."""
        if self.lib.library_dir:
            func()

    def handle_sigterm(self):
        self.shutdown()

    def shutdown(self):
        """Save Library on Application Exit."""
        if self._startup_load is not None:
            self._startup_load.cancel()
            self._startup_load.dismiss()
            self._startup_load = None
            self._after_startup_open = None
        self.close_library(is_shutdown=True)
        logger.info("[SHUTDOWN] Ending Thumbnail Threads...")
        for thread in self.thumb_threads:
            thread.queue.put(Consumer.MARKER_QUIT)

        # wait for threads to quit
        for thread in self.thumb_threads:
            thread.quit()
            thread.wait()

        QApplication.quit()

    def close_library(
        self, is_shutdown: bool = False, *, wait_for_watcher: bool = True
    ) -> Thread | None:
        if self.folders_modal is not None:
            self.folders_modal.invalidate()
        self._music_card_timer.stop()
        if self._music_card_prompt is not None:
            self._music_card_prompt.reject()
        root = self.lib.library_dir
        if root is None:
            logger.info("No Library to Close")
            return None

        self._browsing_queries.cancel()
        self._largest_result_count = 0
        if self.loading_progress is not None and self._manual_scan_token is not None:
            self.loading_progress.finish(self._manual_scan_token)
        self._manual_scan_token = None
        self._management_rescan = False
        self.connections.closed()
        self.management.set_open(False)
        watcher_worker = self._stop_library_watcher(wait=wait_for_watcher)
        logger.info("Closing Library...")
        self.main_window.status_bar.showMessage(Translations["status.library_closing"])
        start_time = time.time()

        # Reset library state
        self._selected.clear()
        self.main_window.preview_panel.stop_media_playback()
        self.main_window.preview_panel.set_selection([])
        self.main_window.search_field.setText("")
        scrollbar: QScrollArea = self.main_window.entry_scroll_area
        scrollbar.verticalScrollBar().setValue(0)
        self.__reset_navigation()

        self.lib.close()
        self._retired_library_caches = [
            (path, cache)
            for path, cache in self._retired_library_caches
            if not cache.wait_until_idle(0)
        ]
        if self.cache_manager is not None:
            self.cache_manager.retire()
            if not self.cache_manager.wait_until_idle(0):
                self._retired_library_caches.append((root, self.cache_manager))
        self.cache_manager = None
        self._discard_pending_thumbnails()
        self.main_window.thumb_layout.refresh_file_icons()

        if is_shutdown:
            return watcher_worker

        self.main_window.setWindowTitle(self.base_title)
        self.frame_content.clear()
        self.main_window.tag_search_picker.hide()
        # Only copied field values can be reused in a different library.
        self.copy_buffer["tags"] = []
        if self.color_manager_panel:
            self.color_manager_panel.reset()

        self.set_clipboard_menu_viability()
        self.set_select_actions_visibility()

        if hasattr(self, "library_info_window"):
            self.library_info_window.close()

        self.main_window.thumb_layout.set_entries([])
        self.main_window.toggle_landing_page(enabled=True)
        self.main_window.landing_widget.animate_logo_in()
        self.main_window.pagination.setHidden(True)
        try:
            self.main_window.menu_bar.rename_library_action.setEnabled(False)
            self.main_window.menu_bar.save_library_backup_action.setEnabled(False)
            self.main_window.menu_bar.close_library_action.setEnabled(False)
            self.main_window.menu_bar.refresh_dir_action.setEnabled(False)
            self.main_window.menu_bar.tag_manager_action.setEnabled(False)
            self.main_window.menu_bar.color_manager_action.setEnabled(False)
            self.main_window.menu_bar.field_template_manager_action.setEnabled(False)
            self.main_window.menu_bar.ignore_modal_action.setEnabled(False)
            self.main_window.menu_bar.new_tag_action.setEnabled(False)
            self.main_window.menu_bar.fix_unlinked_entries_action.setEnabled(False)
            self.main_window.menu_bar.fix_dupe_files_action.setEnabled(False)
            self.main_window.menu_bar.folders_to_tags_action.setEnabled(False)
            self.main_window.menu_bar.library_info_action.setEnabled(False)
        except AttributeError:
            logger.warning(
                "[Library] Could not disable library management menu actions. Is this in a test?"
            )

        # NOTE: Doesn't try to disable during tests
        if self.main_window.menu_bar.add_tag_to_selected_action:
            self.main_window.menu_bar.add_tag_to_selected_action.setEnabled(False)
            self.main_window.menu_bar.remove_tags_from_selected_action.setEnabled(False)

        end_time = time.time()
        self.main_window.status_bar.showMessage(
            Translations.format(
                "status.library_closed", time_span=format_timespan(end_time - start_time)
            )
        )
        return watcher_worker

    def library_workers_for_management(
        self, root: Path | None, *, close_current: bool
    ) -> tuple[list[Thread], list[CacheManager]]:
        workers = [
            worker
            for worker, resource in self._manual_scan_workers.items()
            if root is None or resource == root
        ]
        if (query := self._browsing_queries.worker_for(root)) is not None:
            workers.append(query)
        if (connection_check := self.connections.worker_for(root)) is not None:
            workers.append(connection_check)
        if close_current and (watcher := self.close_library(wait_for_watcher=False)) is not None:
            workers.append(watcher)
        self._folder_macro_workers = {
            worker: path for worker, path in self._folder_macro_workers.items() if worker.is_alive()
        }
        workers.extend(
            worker
            for worker, path in self._folder_macro_workers.items()
            if root is None or path == root
        )
        caches = [
            cache for path, cache in self._retired_library_caches if root is None or path == root
        ]
        return workers, caches

    def _show_folder_macros(self) -> None:
        current = self.folders_modal
        if current is not None and current.stale and not current.applying:
            current.invalidate()
        if self.folders_modal is None:
            try:
                scope = FolderTagScope.capture(self.lib, self.library_registry)
            except FolderTagError as error:
                QMessageBox.warning(
                    self.main_window, Translations["folder_tags.title"],
                    Translations[f"folder_tags.reason.{error.reason}"],
                )
                return
            window = FolderTagWindow(self, scope)
            self.folders_modal = window
            self._folder_macro_workers = {
                worker: path
                for worker, path in self._folder_macro_workers.items()
                if worker.is_alive()
            }
            self._folder_macro_workers[window.worker] = scope.root
            window.closed.connect(lambda: setattr(self, "folders_modal", None))
        self.folders_modal.showNormal()
        self.folders_modal.raise_()
        self.folders_modal.activateWindow()

    def _folder_macro_rules_changed(self) -> None:
        if self.folders_modal is not None:
            self.folders_modal.invalidate_rules()

    @property
    def library_load_active(self) -> bool:
        return self._startup_load is not None

    def backup_library(self):
        logger.info("Backing Up Library...")
        self.main_window.status_bar.showMessage(Translations["status.library_backup_in_progress"])
        start_time = time.time()
        if self.lib.management_dir is None:
            target_path = Library.save_library_backup_to_disk(unwrap(self.lib.library_dir))
        else:
            target_path = Library.save_library_backup_to_disk(
                unwrap(self.lib.library_dir), management_dir=self.lib.management_dir
            )
        end_time = time.time()
        self.main_window.status_bar.showMessage(
            Translations.format(
                "status.library_backup_success",
                path=target_path,
                time_span=format_timespan(end_time - start_time),
            )
        )

    def rename_current_library(self) -> None:
        if self.lib.library_dir is not None:
            record = self.library_registry.find_by_root(self.lib.library_dir)
            if record is not None:
                self.managed_libraries.rename(record)

    @property
    def cache_maintenance_active(self) -> bool:
        return self._cache_maintenance is not None

    @property
    def preview_cache_maintenance_active(self) -> bool:
        return self._pause_cache_previews

    def run_cache_maintenance(
        self, label: str, work: Callable[[], int], done: Callable[[int], None],
        *, pause_previews: bool = True, failed: Callable[[Exception], None] | None = None,
    ) -> None:
        if self.cache_maintenance_active:
            return
        progress = self.loading_progress
        if progress is None:
            try:
                done(work())
            except Exception as error:
                if failed is None:
                    raise
                failed(error)
            return

        engine = self.lib.engine
        result: Future[int] = Future()
        self._cache_maintenance = result
        self._pause_cache_previews = pause_previews
        progress.begin(result, LoadingStep(label))

        timer = QTimer(self)
        timer.setInterval(35)

        def poll() -> None:
            if not result.done():
                return
            timer.stop()
            timer.deleteLater()
            progress.finish(result)
            self._cache_maintenance = None
            self._pause_cache_previews = False
            open_pending, self._after_cache_maintenance = self._after_cache_maintenance, None
            try:
                failures = result.result()
                if self.lib.engine is engine:
                    done(failures)
            except Exception as error:
                logger.exception("Cache maintenance failed")
                if failed is not None:
                    failed(error)
                elif self.lib.engine is engine:
                    self.main_window.status_bar.showMessage(
                        Translations["managed.storage_failed"]
                    )
            finally:
                if open_pending is not None:
                    open_pending()

        def run() -> None:
            try:
                result.set_result(work())
            except Exception as error:
                result.set_exception(error)

        timer.timeout.connect(poll)
        timer.start()
        Thread(target=run, name="TagStudio cache maintenance").start()

    def clear_thumbnail_cache(self) -> None:
        cache = self.cache_manager
        if cache is None or self.cache_maintenance_active:
            return
        label = Translations["settings.clear_thumb_cache.title"]
        def done(failures: int) -> None:
            self.main_window.thumb_layout.refresh_file_icons()
            self.main_window.status_bar.showMessage(
                Translations.format("library.loading.cache_cleaned", count=failures)
            )
        self.run_cache_maintenance(label, cache.clear_cache, done)

    def emit_badge_signals(self, tag_ids: list[int] | set[int], emit_on_absent: bool = True):
        """Emit any connected signals for updating badge icons."""
        logger.info("[emit_badge_signals] Emitting", tag_ids=tag_ids, emit_on_absent=emit_on_absent)
        if TAG_ARCHIVED in tag_ids:
            self.archived_updated.emit(True)  # noqa: FBT003
        elif emit_on_absent:
            self.archived_updated.emit(False)  # noqa: FBT003

        if TAG_FAVORITE in tag_ids:
            self.favorite_updated.emit(True)  # noqa: FBT003
        elif emit_on_absent:
            self.favorite_updated.emit(False)  # noqa: FBT003

    def add_tag_action_callback(self):
        panel = EditTagPanel(self.lib)
        self.modal = Modal(
            panel,
            Translations["tag.new"],
            Translations["tag.create"],
            is_savable=True,
        )

        self.modal.saved.connect(
            lambda: (
                self.lib.add_tag(
                    panel.build_tag(),
                    set(panel.parent_ids),
                    set(panel.aliases),
                    set(panel.exclusion_ids),
                ),
                self.modal.hide(),
            )
        )
        self.modal.show()

    def search_for_tag_callback(self, tag_id: int) -> None:
        """Callback to search for a given Tag ID."""
        self.main_window.search_field.setText(f"tag_id:{tag_id}")
        self.update_browsing_state(BrowsingState.from_tag_id(tag_id, self.browsing_history.current))

    def select_all_action_callback(self):
        """Set the selection to all visible items."""
        self.select_all()

        self.set_clipboard_menu_viability()
        self.set_select_actions_visibility()

        self.main_window.preview_panel.set_selection(self.selected, update_preview=False)

    def select_inverse_action_callback(self):
        """Invert the selection of all visible items."""
        self.select_inverse()

        self.set_clipboard_menu_viability()
        self.set_select_actions_visibility()

        self.main_window.preview_panel.set_selection(self.selected, update_preview=False)

    def clear_select_action_callback(self):
        self.clear_selected()

        self.set_select_actions_visibility()
        self.set_clipboard_menu_viability()
        self.main_window.preview_panel.set_selection(self.selected)

    def open_cover_editor(self, entry_id: int, *, reediting: bool = False) -> None:
        from tagstudio.qt.controllers.cover_crop_dialog import CoverCropDialog

        root = self.lib.library_dir
        engine = self.lib.engine
        if entry_id < 0 or root is None:
            return
        entry = self.lib.get_entry(entry_id)
        if entry is None:
            return
        if reediting:
            source = self.lib.resolve_custom_cover(entry.custom_cover)
            if source is None:
                self._cover_error("cover.missing")
                return
        else:
            selection, _ = QFileDialog.getOpenFileName(
                self.main_window,
                Translations["cover.choose"],
                str(root),
                Translations["cover.image_filter"],
            )
            if not selection:
                return
            source = Path(selection)

        dialog = CoverCropDialog(source, self.main_window, reediting=reediting)
        accepted = dialog.exec()
        payload = dialog.payload
        dialog.deleteLater()
        if not accepted or payload is None or engine is not self.lib.engine:
            return
        try:
            self.lib.set_custom_cover(entry_id, payload)
        except Exception as error:
            logger.error("Could not save cover", entry_id=entry_id, error=error)
            self._cover_error("cover.save_error")
            return
        self._refresh_cover_previews(entry_id)

    def restore_default_cover(self, entry_id: int) -> None:
        engine = self.lib.engine
        if entry_id < 0 or self.lib.library_dir is None:
            return
        choice = QMessageBox.question(
            self.main_window,
            Translations["cover.reset"],
            Translations["cover.reset_prompt"],
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if choice != QMessageBox.StandardButton.Yes or engine is not self.lib.engine:
            return
        try:
            self.lib.clear_custom_cover(entry_id)
        except Exception as error:
            logger.error("Could not clear cover association", entry_id=entry_id, error=error)
            self._cover_error("cover.clear_error")
            return
        self._refresh_cover_previews(entry_id)

    def reveal_cover(self, entry_id: int) -> None:
        if entry_id < 0 or self.lib.library_dir is None:
            return
        entry = self.lib.get_entry(entry_id)
        path = self.lib.resolve_custom_cover(entry.custom_cover) if entry else None
        if path is None:
            self._cover_error("cover.missing")
        else:
            open_file(path, file_manager=True)

    def _cover_error(self, key: str) -> None:
        QMessageBox.warning(self.main_window, Translations["window.title.error"], Translations[key])

    def _refresh_cover_previews(self, entry_id: int) -> None:
        self.update_thumbs()
        if entry_id in self.selected:
            self.main_window.preview_panel.set_selection(self.selected)

    def open_existing_tag_picker(self, entry_id: int | None = None) -> None:
        if self.lib.library_dir is None:
            return
        if entry_id is not None and entry_id not in self.selected:
            self.toggle_item_selection(item_id=entry_id, append=False, bridge=False)
        if self.selected:
            self.add_tag_modal.show()

    def open_remove_tags_dialog(self) -> None:
        entry_ids = self.selected
        if not entry_ids or self.lib.library_dir is None:
            return
        labels = {
            tag.id: self.lib.tag_display_name(tag)
            for entry in self.lib.get_entries_full(entry_ids)
            for tag in entry.tags
            if tag.id not in SYSTEM_TAG_IDS
        }
        if not labels:
            QMessageBox.information(
                self.main_window,
                Translations["tags.remove_from_selection"],
                Translations["tags.none_to_remove"],
            )
            return

        dialog = RemoveTagsDialog(labels, self.main_window)
        if dialog.exec():
            self.remove_entry_tag_associations(entry_ids, dialog.checked_ids())

    def remove_entry_tag_associations(self, entry_ids: list[int], tag_ids: list[int]) -> None:
        self.lib.remove_tags_from_entries(entry_ids, tag_ids)
        self.main_window.thumb_layout.remove_tags(entry_ids, tag_ids)
        for thumb in self.main_window.thumb_layout._item_thumbs:
            if thumb.item_id in entry_ids:
                for badge, tag_id in BADGE_TAGS.items():
                    if tag_id in tag_ids:
                        thumb.assign_badge(badge, value=False)
        self.main_window.preview_panel.set_selection(self.selected, update_preview=False)

    def add_tags_to_selected_callback(self, tag_ids: list[int]):
        selected: list[int] = self.selected
        self.main_window.thumb_layout.add_tags(selected, tag_ids)
        self.lib.add_tags_to_entries(selected, tag_ids)
        self.emit_badge_signals(tag_ids, emit_on_absent=False)

    def delete_files_callback(self, origin_path: str | Path, origin_id: int | None = None):
        """Callback to send on or more files to the system trash.

        If 0-1 items are currently selected, the origin_path is used to delete the file
        from the originating context menu item.
        If there are currently multiple items selected,
        then the selection buffer is used to determine the files to be deleted.

        Args:
            origin_path(str): The file path associated with the widget making the call.
                May or may not be the file targeted, depending on the selection rules.
            origin_id(id): The entry ID associated with the widget making the call.
        """
        pending: list[tuple[int | None, Path]] = []
        library_dir, engine = self.lib.library_dir, self.lib.engine
        if library_dir is None or engine is None:
            return
        library_dir = library_dir.absolute()
        selected = self.selected

        if len(selected) <= 1 and origin_path:
            entry_id = origin_id if origin_id is not None else (selected[0] if selected else None)
            pending.append((entry_id, Path(origin_path)))
        else:
            for entry_id in selected:
                if entry := self.lib.get_entry(entry_id):
                    pending.append((entry_id, entry.path))
        if not pending:
            return
        unavailable = self.lib.get_disconnected_ids(
            (entry_id for entry_id, _ in pending if entry_id is not None)
        )
        if unavailable:
            self.main_window.status_bar.showMessage(Translations["connections.unavailable"], 5000)
            return

        root = library_dir.resolve()
        snapshots: dict[Path, os.stat_result] = {}
        for _, path in pending:
            try:
                file = library_dir / path
                if file.resolve(strict=True).is_relative_to(root):
                    snapshots[file] = file.stat(follow_symlinks=False)
            except OSError, RuntimeError:
                continue

        confirmed = self.delete_file_confirmation(len(pending), pending[0][1])
        if (
            confirmed != QMessageBox.ButtonRole.DestructiveRole.value
            or self.lib.engine is not engine
        ):
            return

        deleted_count = 0
        for index, (entry_id, path) in enumerate(pending):
            file = library_dir / path
            original = snapshots.get(file)
            if original is None:
                continue
            try:
                relative = file.relative_to(library_dir)
                if not file.resolve(strict=True).is_relative_to(root) or not os.path.samestat(
                    original, file.stat(follow_symlinks=False)
                ):
                    continue
            except OSError, ValueError, RuntimeError:
                continue
            if entry_id is not None:
                entry = self.lib.get_entry(entry_id)
                if entry is None or entry.path != relative:
                    continue

            if not origin_path or library_dir / Path(origin_path) == file:
                self.main_window.preview_panel.stop_media_playback()
            msg = Translations.format(
                "status.deleting_file", i=index, count=len(pending), path=path
            )
            self.main_window.status_bar.showMessage(msg)
            self.main_window.status_bar.repaint()

            moved = delete_file(file)
            if self.lib.engine is not engine:
                return
            if moved:
                deleted_count += 1
                if entry_id is not None:
                    self.lib.remove_entries([entry_id])

        self.clear_select_action_callback()
        self.update_browsing_state()

        if 0 < deleted_count < len(pending):
            msg = Translations.format("status.deleted_partial_warning", count=deleted_count)
        else:
            msg = (
                Translations["status.deleted_none"],
                Translations["status.deleted_file_singular"],
                Translations.format("status.deleted_file_plural", count=deleted_count),
            )[min(deleted_count, 2)]
        self.main_window.status_bar.showMessage(msg)
        self.main_window.status_bar.repaint()

    def delete_file_confirmation(self, count: int, filename: Path | None = None) -> int:
        """A confirmation dialogue box for deleting files.

        Args:
            count(int): The number of files to be deleted.
            filename(Path | None): The filename to show if only one file is to be deleted.
        """
        # NOTE: Windows + send2trash will PERMANENTLY delete files which cannot be moved to the
        # Recycle Bin. This is done without any warning, so this message is currently the
        # best way I've got to inform the user.
        # https://github.com/arsenetar/send2trash/issues/28
        # This warning is applied to all platforms until at least macOS and Linux can be verified
        # to not exhibit this same behavior.
        perm_warning_msg = Translations.format(
            "trash.dialog.permanent_delete_warning", trash_term=trash_term()
        )
        perm_warning: str = header(
            perm_warning_msg, 4, get_ui_color(ColorType.PRIMARY, UiColor.RED)
        )

        msg = QMessageBox()
        msg.setStyleSheet("font-weight:normal;")
        msg.setTextFormat(Qt.TextFormat.RichText)
        msg.setWindowTitle(
            Translations["trash.dialog.title.singular"]
            if count == 1
            else Translations["trash.dialog.title.plural"]
        )
        msg.setIcon(QMessageBox.Icon.Warning)
        if count <= 1:
            msg_text = Translations.format(
                "trash.dialog.move.confirmation.singular", trash_term=trash_term()
            )
            msg.setText(
                f"{header(msg_text, 3)}"
                f"{header(Translations['trash.dialog.disambiguation_warning.singular'], 4)}"
                f"{filename if filename else ''}"
                f"{perm_warning}<br>"
            )
        elif count > 1:
            msg_text = Translations.format(
                "trash.dialog.move.confirmation.plural",
                count=count,
                trash_term=trash_term(),
            )
            msg.setText(
                f"{header(msg_text, 3)}"
                f"{header(Translations['trash.dialog.disambiguation_warning.plural'], 4)}"
                f"{perm_warning}<br>"
            )

        yes_button: QPushButton = msg.addButton(
            Translations["generic.yes_alt"], QMessageBox.ButtonRole.YesRole
        )
        msg.addButton(Translations["generic.no_alt"], QMessageBox.ButtonRole.NoRole)
        msg.setDefaultButton(yes_button)

        return msg.exec()

    def _stop_library_watcher(self, *, wait: bool = True) -> Thread | None:
        if self._live_index is not None:
            watcher_worker = self._live_index.close(wait=wait)
            self._live_index = None
            return watcher_worker
        return None

    def sync_library_watcher(self, watch: LibraryWatch | None = None) -> None:
        self._stop_library_watcher()
        if (
            self.settings.watch_library
            and self.lib.library_dir is not None
            and os.name == "nt"
            and not getattr(self.args, "ci", False)
        ):
            from tagstudio.qt.controllers.live_library_index import LiveLibraryIndex

            try:
                self._live_index = LiveLibraryIndex(self, self._record_files_added, watch=watch)
            except OSError:
                if watch is not None:
                    watch.close()
                logger.exception("Could not start the library watcher")
        elif watch is not None:
            watch.close()

    def add_new_files_callback(self, *, show_progress: bool = True, startup_scan: bool = False):
        """Enumerate files in a worker and serialize writes with the live index."""
        root = self.lib.library_dir
        if root is None or self._manual_scan_token is not None:
            return
        background = QApplication.applicationState() != Qt.ApplicationState.ApplicationActive
        token = object()
        self._manual_scan_token = token
        snapshot = Library()
        snapshot.library_dir = root
        snapshot.management_dir = self.lib.management_dir
        snapshot.resource_root_identity = self.lib.resource_root_identity
        snapshot.engine = self.lib.engine
        tracker = RefreshTracker(snapshot)

        progress = self.loading_progress if show_progress else None
        if progress is not None:
            progress.begin(token, LoadingStep(Translations["library.refresh.scanning_preparing"]))
        added_ids: list[int] = []
        save = tracker.save_new_files(added_ids)
        scan_completed = False
        scan_error: Exception | None = None
        total = 0
        updates: Queue[tuple[int, int] | None] = Queue()

        def scan() -> None:
            nonlocal scan_completed, scan_error
            try:
                for count in tracker.refresh_dir(root):
                    if self._manual_scan_token is not token:
                        return
                    updates.put((count, tracker.files_count))
                scan_completed = True
            except Exception as error:
                scan_error = error
                logger.warning("Library scan failed", root=root, error=error)
            finally:
                updates.put(None)

        def finish() -> None:
            if progress is not None:
                progress.finish(token)
            if self._manual_scan_token is token:
                self._manual_scan_token = None
                if scan_completed:
                    self.connections.check()
                if self._live_index is not None:
                    self._live_index.pause_writes = False
                if tracker.changed:
                    self.update_browsing_state()
                    self.main_window.preview_panel.set_selection(self.selected)
                self._record_files_added(
                    len(added_ids), startup=startup_scan, background=background
                )
                if scan_error is not None:
                    self.main_window.status_bar.showMessage(
                        Translations.format("library.loading.scan_failed", error=str(scan_error))
                    )
                if self._management_rescan:
                    self._management_rescan = False
                    self.add_new_files_callback()

        def save_step() -> None:
            nonlocal scan_error
            if self._manual_scan_token is not token:
                finish()
                return
            try:
                count = next(save)
            except StopIteration:
                finish()
            except Exception as error:
                scan_error = error
                logger.warning("Could not save library scan", root=root, error=error)
                finish()
            else:
                if progress is not None:
                    progress.report(token, indexing_step(count, total))
                QTimer.singleShot(0, save_step)

        def scan_finished() -> None:
            nonlocal total
            if not scan_completed or self._manual_scan_token is not token:
                finish()
                return
            if self._live_index is not None:
                self._live_index.flush_moves_before_manual_save()
                self._live_index.pause_writes = True
            tracker.library = self.lib
            total = len(tracker.tracked_files) + tracker.files_count
            save_step()

        timer = QTimer(self)
        timer.setInterval(35)

        def update_progress() -> None:
            while True:
                try:
                    update = updates.get_nowait()
                except Empty:
                    return
                if update is None:
                    self._manual_scan_workers.pop(worker, None)
                    timer.stop()
                    timer.deleteLater()
                    scan_finished()
                    return
                if progress is not None:
                    count, found = update
                    progress.report(
                        token,
                        LoadingStep(
                            Translations.format(
                                "library.refresh.scanning.plural",
                                searched_count=f"{count:n}",
                                found_count=f"{found:n}",
                            )
                        ),
                    )

        worker = Thread(target=scan, daemon=True, name="TagStudio library scan")
        self._manual_scan_workers[worker] = root
        timer.timeout.connect(update_progress)
        timer.start()
        worker.start()

    def new_file_macros_runnable(self, new_ids):
        """Threaded method that runs macros on a set of Entry IDs."""
        # for i, id in enumerate(new_ids):
        # 	# pb.setValue(i)
        # 	# pb.setLabelText(f'Running Configured Macros on {i}/{len(new_ids)} New Entries')
        # 	# self.run_macro('autofill', id)
        yield 0

    def run_macros(self, name: MacroID, entry_ids: list[int]):
        """Run a specific Macro on a group of given entry_ids."""
        for entry_id in entry_ids:
            self.run_macro(name, entry_id)

    def run_macro(self, name: MacroID, entry_id: int):
        """Run a specific Macro on an Entry given a Macro name."""
        entry: Entry = unwrap(self.lib.get_entry(entry_id))
        source = "" if entry.path.parent == Path(".") else entry.path.parts[0].lower()

        logger.info(
            "running macro",
            source=source,
            macro=name,
            entry_id=entry.id,
            grid_idx=entry_id,
        )

        if name == MacroID.AUTOFILL:
            for macro_id in MacroID:
                if macro_id == MacroID.AUTOFILL:
                    continue
                self.run_macro(macro_id, entry_id)

    def sorting_direction_callback(self):
        logger.info("Sorting Direction Changed", ascending=self.main_window.sorting_direction)
        self.update_browsing_state(
            self.browsing_history.current.with_sorting_direction(self.main_window.sorting_direction)
        )

    def sorting_mode_callback(self):
        logger.info("Sorting Mode Changed", mode=self.main_window.sorting_mode)
        self.update_browsing_state(
            self.browsing_history.current.with_sorting_mode(self.main_window.sorting_mode)
        )

    def thumb_size_callback(self, size: int):
        """Perform actions needed when the thumbnail size selection is changed."""
        spacing_divisor: int = 10
        min_spacing: int = 12

        for it in self.main_window.thumb_layout._item_thumbs:
            it.resize(self.main_window.thumb_size, self.main_window.thumb_size)
            it.thumb_size = (self.main_window.thumb_size, self.main_window.thumb_size)
            it.setFixedSize(self.main_window.thumb_size, self.main_window.thumb_size)
            it.thumb_button.thumb_size = (self.main_window.thumb_size, self.main_window.thumb_size)
            it.set_filename_visibility(it.show_filename_label)
        self.main_window.thumb_layout.setSpacing(
            min(self.main_window.thumb_size // spacing_divisor, min_spacing)
        )
        self.main_window.thumb_layout.invalidate()

    def show_hidden_entries_callback(self):
        logger.info("Show Hidden Entries Changed", exclude=self.main_window.show_hidden_entries)
        self.update_browsing_state(
            self.browsing_history.current.with_show_hidden_entries(
                self.main_window.show_hidden_entries
            )
        )

    def mouse_navigation(self, event: QMouseEvent):
        # print(event.button())
        if event.button() == Qt.MouseButton.ForwardButton:
            self.navigation_callback(1)
        elif event.button() == Qt.MouseButton.BackButton:
            self.navigation_callback(-1)

    def page_move(self, value: int, absolute=False) -> None:
        logger.info("page_move", value=value, absolute=absolute)

        current = self.browsing_history.current
        if not absolute:
            current.page_index += value
        else:
            current.page_index = value
        current.page_index = clamp(current.page_index, 0, max(0, self.pages_count - 1))

        # TODO: The back mouse button will no longer move to the previous page and
        # instead goto the previous query passing a new state to update_browsing_state
        # will get this behaviour back but would mess with persisting page scroll positions
        self.update_browsing_state()

    def navigation_callback(self, delta: int) -> None:
        """Callback for the Forwads and Backwards Navigation Buttons next to the search bar."""
        logger.info(
            "navigation_callback",
            delta=delta,
        )

        self.main_window.tag_search_completer.popup().hide()
        self._finish_search_edit()
        self.browsing_history.move(delta)
        current = self.browsing_history.current
        self.main_window.set_sorting(current.sorting_mode, ascending=current.ascending)

        self.update_browsing_state()

    def copy_fields_action_callback(self):
        if len(self.selected) > 0:
            entry = self.lib.get_entry_full(self.selected[0])
            if entry:
                self.copy_buffer["fields"] = entry.fields
                self.copy_buffer["tags"] = [
                    tag.id for tag in entry.tags if tag.id not in SYSTEM_TAG_IDS
                ]
        self.set_clipboard_menu_viability()

    def paste_fields_action_callback(self):
        for id in self.selected:
            entry = self.lib.get_entry_full(id, with_fields=True, with_tags=False)
            if not entry:
                continue
            existing_fields = entry.fields
            for field in self.copy_buffer["fields"]:
                exists = False
                for e in existing_fields:
                    if field == e:
                        exists = True
                if not exists:
                    self.lib.add_field_to_entries(id, field=field)
            self.lib.add_tags_to_entries(id, self.copy_buffer["tags"])
        if len(self.selected) > 1:
            if TAG_ARCHIVED in self.copy_buffer["tags"]:
                self.update_badges({BadgeType.ARCHIVED: True}, origin_id=0, add_tags=False)
            if TAG_FAVORITE in self.copy_buffer["tags"]:
                self.update_badges({BadgeType.FAVORITE: True}, origin_id=0, add_tags=False)
        else:
            self.main_window.preview_panel.set_selection(self.selected)

    def toggle_item_selection(self, item_id: int, append: bool, bridge: bool):
        """Toggle the selection of an item in the Thumbnail Grid.

        If an item is not selected, this selects it. If an item is already selected, this will
        deselect it as long as append and bridge are False.

        Args:
            item_id(int): The ID of the item/entry to select.
            append(bool): Whether or not to add this item to the previous selection
                or to restart the selection with this item.
                Setting to True acts like "Ctrl + Click" selecting.
            bridge(bool): Whether or not to select items in the visual range of the last item
                selected and this current item.
                Setting to True acts like "Shift + Click" selecting.
        """
        logger.info("[QtDriver] Selecting Items:", item_id=item_id, append=append, bridge=bridge)
        if append:
            self.select_entry(item_id)
        elif bridge:
            self.select_to_entry(item_id)
        else:
            self.clear_selected()
            self.select_entry(item_id)

        self.set_clipboard_menu_viability()
        self.set_select_actions_visibility()

        self.main_window.preview_panel.set_selection(self.selected)

    def set_clipboard_menu_viability(self):
        if len(self.selected) == 1:
            self.main_window.menu_bar.copy_fields_action.setEnabled(True)
        else:
            self.main_window.menu_bar.copy_fields_action.setEnabled(False)
        if self.selected and (self.copy_buffer["fields"] or self.copy_buffer["tags"]):
            self.main_window.menu_bar.paste_fields_action.setEnabled(True)
        else:
            self.main_window.menu_bar.paste_fields_action.setEnabled(False)

    def set_select_actions_visibility(self):
        if not self.main_window.menu_bar.add_tag_to_selected_action:
            return

        if self.frame_content:
            self.main_window.menu_bar.select_all_action.setEnabled(True)
            self.main_window.menu_bar.select_inverse_action.setEnabled(True)
        else:
            self.main_window.menu_bar.select_all_action.setEnabled(False)
            self.main_window.menu_bar.select_inverse_action.setEnabled(False)

        self.main_window.menu_bar.remove_tags_from_selected_action.setEnabled(bool(self.selected))
        if self.selected:
            self.main_window.menu_bar.add_tag_to_selected_action.setEnabled(True)
            self.main_window.menu_bar.clear_select_action.setEnabled(True)
            self.main_window.menu_bar.delete_file_action.setEnabled(True)
        else:
            self.main_window.menu_bar.add_tag_to_selected_action.setEnabled(False)
            self.main_window.menu_bar.clear_select_action.setEnabled(False)
            self.main_window.menu_bar.delete_file_action.setEnabled(False)

    def _connect_search_controls(self) -> None:
        window = self.main_window
        field = window.search_field
        field.textChanged.connect(self.update_completions_list)
        field.textEdited.connect(self._search_text_edited)
        field.edit_ended.connect(self._leave_search_field)
        field.candidates_requested.connect(self._show_tag_candidates)
        window.tag_search_completer.activated[str].connect(self._accept_tag_completion)
        window.search_field_completer.activated.connect(lambda _text: self._search_timer.start())
        field.returnPressed.connect(self._submit_search)
        window.search_button.clicked.connect(self._submit_search)
        window.exact_search_checkbox.clicked.connect(self._submit_search)
        window.tag_search_checkbox.clicked.connect(self._submit_search)
        window.tag_search_picker.tag_toggled.connect(self._toggle_search_tag)
        window.pagination.index.connect(lambda page: self.page_move(page, absolute=True))
        window.pagination.page_size_changed.connect(self._change_search_page_size)
        window.thumb_layout.visible_changed.connect(self._remember_scroll_position)

    def _toggle_search_tag(self, name: str, checked: bool) -> None:
        field = self.main_window.search_field
        field.setText(toggle_search_tag(field.text(), name, checked))
        self._submit_search()

    def _remember_scroll_position(self, entry_id: int) -> None:
        current = self.browsing_history.current
        current.page_positions[current.page_index] = entry_id

    def _change_search_page_size(self, page_size: SearchPageSize) -> None:
        previous = self.settings.search_page_size
        if not self.lib.library_dir or previous == page_size:
            return
        self.settings.search_page_size = page_size
        try:
            self.settings.save()
        except OSError:
            self.settings.search_page_size = previous
            self.main_window.pagination.set_page_size(previous)
            self.main_window.status_bar.showMessage(Translations["settings.search_page_save_error"])
            return
        current = self.browsing_history.current
        # Preserve the first visible item, including its position within the old page.
        anchor = current.page_positions.get(current.page_index)
        position = 0 if previous == "unlimited" else current.page_index * previous
        if anchor is not None and anchor in self.frame_content:
            position += self.frame_content.index(anchor)
        elif self.frame_content:
            anchor = self.frame_content[0]
        current.page_index = 0 if page_size == "unlimited" else position // page_size
        current.page_positions = {current.page_index: anchor} if anchor is not None else {}
        self.update_browsing_state()

    def _sync_quick_tags(self, query: str) -> None:
        window = self.main_window
        picker = window.tag_search_picker
        enabled = window.tag_search_checkbox.isChecked() and self.lib.library_dir is not None
        if enabled:
            picker.set_tags(self.lib.user_tag_names())
            picker.set_selected(exact_tag_names(query.strip()))
        picker.setVisible(enabled)

    def _accept_tag_completion(self, text: str) -> None:
        self.main_window.search_field.setText(text)
        self._search_timer.stop()
        self._update_live_search()

    def _finish_search_edit(self) -> None:
        self._search_timer.stop()
        self._live_search_edit = False

    def _leave_search_field(self) -> None:
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._update_live_search()
        self._finish_search_edit()

    def _search_text_edited(self, _text: str) -> None:
        self._search_timer.start()
        self._show_tag_candidates()

    def _show_tag_candidates(self) -> None:
        window = self.main_window
        if not window.tag_search_checkbox.isChecked() or not self.lib.library_dir:
            return
        field = window.search_field
        text = field.text()
        # QLineEdit measures cursor positions in UTF-16 code units.
        offset = field.cursorPosition() * 2
        cursor = len(text.encode("utf-16-le")[:offset].decode("utf-16-le", errors="ignore"))
        edit = tag_search_edit(text, cursor)
        names = self.lib.tag_search_candidates(
            edit.term, edit.selected, show_hidden=window.show_hidden_entries
        )
        completer = window.tag_search_completer
        completer.set_candidates({name: edit.complete(name) for name in names})
        if names and edit.term:
            completer.complete()
        else:
            completer.popup().hide()

    def _submit_search(self) -> None:
        self.main_window.tag_search_completer.popup().hide()
        self._search_timer.stop()
        self._apply_search(live=False)
        self._finish_search_edit()

    def _update_live_search(self) -> None:
        self._apply_search(live=True)

    def _apply_search(self, *, live: bool) -> None:
        window = self.main_window
        current = self.browsing_history.current
        query = window.search_field.text()
        exact = window.exact_search_checkbox.isChecked()
        tags = window.tag_search_checkbox.isChecked()
        unchanged = (query, exact, tags) == (
            current.query or "",
            current.exact_search,
            current.tag_search,
        )
        if unchanged and (current.literal_search or not query):
            return

        state = replace(
            current,
            query=query,
            literal_search=True,
            exact_search=exact,
            tag_search=tags,
            page_index=0,
            page_positions={},
            ascending=window.sorting_direction,
        )
        if window.sorting_mode != state.sorting_mode:
            state = state.with_sorting_mode(window.sorting_mode)
        state = state.with_show_hidden_entries(window.show_hidden_entries)
        try:
            _ = state.ast
        except ParsingError as error:
            invalid_syntax = Translations["status.results.invalid_syntax"]
            window.status_bar.showMessage(f'{invalid_syntax} "{query}"')
            if not live:
                window.exact_search_checkbox.setChecked(current.exact_search)
                window.tag_search_checkbox.setChecked(current.tag_search)
            logger.info("[QtDriver] Could not parse search query", error=error)
            return

        if self._live_search_edit and (exact, tags) == (current.exact_search, current.tag_search):
            self.browsing_history.replace_current(state)
            self.update_browsing_state()
        else:
            self.update_browsing_state(state)
        self._live_search_edit = live

    def update_completions_list(self, text: str) -> None:
        if self.main_window.tag_search_checkbox.isChecked():
            self.main_window.tag_search_picker.set_selected(exact_tag_names(text.strip()))

    def _discard_pending_thumbnails(self) -> None:
        for queue in (self.thumb_cache_queue, self.thumb_shell_queue, self.thumb_job_queue):
            discard_thumbnail_jobs(queue)

    def update_thumbs(self, *, preserve_previews: bool = False):
        """Update search thumbnails."""
        current = self.browsing_history.current
        query = (current.query or "").strip()
        names = exact_tag_names(query) if current.tag_search else set()
        filename_term = query if current.exact_search and not current.tag_search else ""
        self.main_window.thumb_layout.set_entries(
            self.frame_content,
            self._search_groups,
            self._search_matched_tags,
            filename_term=filename_term,
            tag_terms=names,
            preserve_previews=preserve_previews,
        )
        self.main_window.thumb_layout.update()
        self.main_window.update()

    def update_badges(self, badge_values: dict[BadgeType, bool], origin_id: int, add_tags=True):
        """Update the tag badges for item_thumbs.

        Args:
            badge_values(dict[BadgeType, bool]): The BadgeType and associated viability state.
            origin_id(int): The ID of the item_thumb calling this method. If the ID is found as a
                part of the current selection, or if the ID is 0, the the entire current selection
                will be updated. Otherwise, only item_thumbs with that ID will be updated.
            add_tags(bool): Flag determining if tags associated with the badges need to be added to
                the items. Defaults to True.
        """
        entry_ids = (
            set(self._selected.keys())
            if (origin_id == 0 or origin_id in self._selected)
            else {origin_id}
        )

        if not add_tags:
            for thumb in self.main_window.thumb_layout._item_thumbs:
                if thumb.item_id in entry_ids:
                    for badge_type, value in badge_values.items():
                        thumb.assign_badge(badge_type, value)
            return

        entry_ids.discard(-1)
        entry_ids.discard(None)
        if not entry_ids:
            return
        layout = self.main_window.thumb_layout
        for badge_type, value in badge_values.items():
            engine = self.lib.engine
            tag = BADGE_TAGS[badge_type]
            opposite = TAG_FAVORITE if tag == TAG_ARCHIVED else TAG_ARCHIVED
            conflicts = (
                self.lib.opposite_badges(entry_ids, tag)
                if value
                else self.lib.conflicting_badges(entry_ids)
            )
            if conflicts:
                direction = "archive" if tag == TAG_ARCHIVED else "favorite"
                if value:
                    prefix = "switch" if len(entry_ids) == 1 else "batch"
                    key = f"management.{prefix}_{direction}"
                else:
                    key = f"management.resolve_{direction}"
                if not confirm(self.main_window, Translations.format(key, count=len(conflicts))):
                    for thumb in layout._item_thumbs:
                        if thumb.item_id == origin_id:
                            thumb.assign_badge(badge_type, not value)
                    return
            if self.lib.engine is not engine:
                return
            self.lib.set_management_badge(entry_ids, tag, enabled=value)
            if value:
                layout.remove_tags(entry_ids, [opposite])
                layout.add_tags(entry_ids, [tag])
            else:
                layout.remove_tags(entry_ids, [tag])
            for thumb in layout._item_thumbs:
                if thumb.item_id in entry_ids:
                    thumb.assign_badge(badge_type, value)
                    if value:
                        other_type = next(
                            kind for kind, id_ in BADGE_TAGS.items() if id_ == opposite
                        )
                        thumb.assign_badge(other_type, value=False)
        self.refresh_management_view(preserve_previews=True)

    @property
    def management(self) -> LibraryManagement:
        if isinstance(window := getattr(self, "main_window", None), MainWindow):
            self._management.bind(window)
        return self._management

    def refresh_music_card_names(self) -> None:
        if isinstance(window := getattr(self, "main_window", None), MainWindow):
            window.thumb_layout.refresh_music_card_names()

    def _record_files_added(self, count: int, *, startup=False, background=False) -> None:
        self.management.files_added(count, startup=startup, background=background)
        if count:
            self._schedule_music_card_prompt()

    def _schedule_music_card_prompt(self) -> None:
        if (
            self.settings.music_card_metadata is None
            and self.lib.library_dir is not None
            and not self._music_card_prompted
            and not self._music_card_timer.isActive()
        ):
            self._music_card_timer.start(0)

    def _ask_music_card_preference(self) -> None:
        if (
            self.settings.music_card_metadata is not None
            or self.lib.library_dir is None
            or self._music_card_prompted
        ):
            return
        if (
            self._manual_scan_token is not None
            or QApplication.activeModalWidget() is not None
            or self.management._notice is not None
        ):
            self._music_card_timer.start(250)
            return
        try:
            if not self.lib.has_entries_with_suffixes(MUSIC_SUFFIXES):
                return
        except SQLAlchemyError as error:
            logger.warning("Could not check the library for music files", error=error)
            return

        self._music_card_prompted = True
        dialog = MusicCardPreferenceDialog(self.main_window)
        self._music_card_prompt = dialog
        dialog.finished.connect(lambda _result: self._finish_music_card_preference(dialog))
        dialog.open()

    def _finish_music_card_preference(self, dialog: MusicCardPreferenceDialog) -> None:
        self._music_card_prompt = None
        choice = dialog.choice
        dialog.deleteLater()
        if choice is None or self.settings.music_card_metadata is not None:
            return
        try:
            self.settings.model_copy(update={"music_card_metadata": choice}).save()
        except (OSError, ValueError):
            QMessageBox.warning(
                self.main_window,
                Translations["music_cards.prompt_title"],
                Translations["music_cards.save_error"],
            )
            return
        self.settings.music_card_metadata = choice
        self.refresh_music_card_names()

    def request_management_rescan(self) -> None:
        if self._manual_scan_token is None:
            self.add_new_files_callback()
        else:
            self._management_rescan = True

    def refresh_management_view(
        self, *, reset_page: bool = False, preserve_previews: bool = False
    ) -> None:
        if reset_page:
            self._selected.clear()
            self.browsing_history.current.page_index = 0
            self.browsing_history.current.page_positions.clear()
        self.update_browsing_state(preserve_previews=preserve_previews)
        self.main_window.preview_panel.set_selection(
            self.selected, update_preview=not preserve_previews
        )

    def clear_item_new_status(self, origin_id: int) -> None:
        if self.lib.library_dir is None or origin_id < 0:
            return
        ids = self.selected if origin_id in self.selected else [origin_id]
        if self.lib.clear_new_status(ids):
            self.connections.import_status_changed()
            self.refresh_management_view(reset_page=True)

    def update_browsing_state(
        self,
        state: BrowsingState | None = None,
        *,
        page: BrowsingPage | None = None,
        preserve_previews: bool = False,
    ) -> None:
        """Navigates to a new BrowsingState when state is given, otherwise updates the results."""
        if not self.lib.library_dir:
            logger.info("Library not loaded")
            return

        if state:
            self._finish_search_edit()
            self.browsing_history.push(state)

        current = self.browsing_history.current
        if not self._search_timer.isActive():
            window = self.main_window
            window.exact_search_checkbox.setChecked(current.exact_search)
            window.tag_search_checkbox.setChecked(current.tag_search)
            completer = (
                window.tag_search_completer if current.tag_search else window.search_field_completer
            )
            if window.search_field.completer() is not completer:
                window.search_field.setCompleter(completer)
            if window.search_field.text() != (current.query or ""):
                window.search_field.setText(current.query or "")
            self._sync_quick_tags(current.query or "")
            self.update_completions_list(current.query or "")

        if page is None:
            self.main_window.status_bar.showMessage(Translations["status.library_search_query"])
            Ignore.get_patterns(
                self.lib.library_dir, include_global=True, management_dir=self.lib.management_dir
            )
            page_size = self.settings.search_page_size
            engine = self.lib.engine
            if (
                engine is not None
                and engine.url.database != ":memory:"
                and (page_size == "unlimited" or self._largest_result_count >= 2000)
            ):
                def deliver(result: BrowsingPage | None, index: int) -> None:
                    if (
                        self.lib.engine is not engine
                        or self.browsing_history.current is not current
                    ):
                        return
                    self.main_window.pagination.setEnabled(True)
                    if result is None:
                        self.management.finish_open(success=False)
                        self.main_window.status_bar.showMessage(
                            Translations["status.library_search_failed"]
                        )
                        return
                    current.page_index = index
                    self._show_browsing_page(
                        result, navigated=state is not None, preserve_previews=preserve_previews
                    )

                self.main_window.pagination.setEnabled(False)
                self._browsing_queries.submit(
                    self.lib, current, page_size, self.management.rules, self.management.filters,
                    deliver,
                )
                return
            page = query_browsing_page(
                self.lib,
                current,
                page_size,
                self.management.rules,
                self.management.filters,
            )
        self._browsing_queries.cancel()
        self.main_window.pagination.setEnabled(True)
        self._show_browsing_page(
            page, navigated=state is not None, preserve_previews=preserve_previews
        )

    def _show_browsing_page(
        self, page: BrowsingPage, *, navigated: bool, preserve_previews: bool = False
    ) -> None:
        current = self.browsing_history.current
        results = page.results
        self._largest_result_count = max(self._largest_result_count, results.total_count)
        self.pages_count = page.total_pages
        logger.info("items to render", count=len(results))

        # inform user about completed search
        self.main_window.status_bar.showMessage(
            Translations.format(
                "status.results_found",
                count=results.total_count,
                time_span=format_timespan(page.duration),
            )
        )

        # update page content
        self.frame_content = results.ids
        self._search_groups = results.groups
        self._search_matched_tags = results.matched_tags
        entry_id = (
            self.last_selected if navigated else current.page_positions.get(current.page_index)
        )
        if entry_id is not None and not preserve_previews:
            self.main_window.thumb_layout.scroll_to(entry_id)
        self.update_thumbs(preserve_previews=preserve_previews)

        self.main_window.pagination.update_buttons(
            self.pages_count, current.page_index, emit=False, total_count=results.total_count
        )
        self.management.update_controls(page.management_counts, page.new_results)
        self.management.finish_open(success=True)

    def remove_recent_library(self, item_key: str):
        self.cached_values.beginGroup(AppCacheItems.LIBS_LIST)
        self.cached_values.remove(item_key)
        self.cached_values.endGroup()
        self.cached_values.sync()

    @staticmethod
    def _has_library_data(path: Path) -> bool:
        metadata = path / TS_FOLDER_NAME
        return (metadata / SQL_FILENAME).is_file() or (metadata / JSON_FILENAME).is_file()

    def _startup_library_path(self) -> Path | None:
        explicit_path = self.args.open.strip() if self.args.open else ""
        if explicit_path:
            return Path(explicit_path)
        if self.settings.open_last_loaded_on_startup:
            last_id = self.cached_values.value("library/last-id", "", type=str)
            if last_id:
                record = self.library_registry.get(last_id)
                return record.resource_root if record is not None and record.connected else None
            raw = self.cached_values.value(AppCacheItems.LAST_LIBRARY, "", type=str)
            return decode_library_path(raw, self.portable_root)
        return None

    def _stored_library_path(self, path: Path) -> str:
        return encode_library_path(path, self.portable_root)

    def open_recent_library(self, path: Path):
        if self._defer_open_during_startup(partial(self.open_recent_library, path)):
            return
        record = self.library_registry.find_by_root(path, include_disconnected=True)
        if record is not None or self.portable_root is not None:
            self.managed_libraries.open_resource(path, allow_new=False)
            return
        if self._has_library_data(path):
            self.open_library(path, allow_creation=False)
            return
        self.show_error_message(
            error_name=Translations["menu.file.missing_library.title"],
            error_desc=Translations.format("menu.file.missing_library.message", library=path),
        )

    def update_libs_list(self, path: Path | str):
        """Add library to list in SettingItems.LIBS_LIST."""
        item_limit: int = 10
        encoded = self._stored_library_path(Path(path))
        opened = decode_library_path(encoded, self.portable_root)

        self.cached_values.beginGroup(AppCacheItems.LIBS_LIST)

        all_libs = {str(time.time()): encoded}

        for item_key in self.cached_values.allKeys():
            item_path = str(self.cached_values.value(item_key, type=str))
            if decode_library_path(item_path, self.portable_root) != opened:
                all_libs[item_key] = item_path

        # sort items, most recent first
        all_libs_list = sorted(all_libs.items(), key=lambda item: item[0], reverse=True)

        # remove previously saved items
        self.cached_values.remove("")

        for item_key, item_value in all_libs_list[:item_limit]:
            self.cached_values.setValue(item_key, item_value)

        self.cached_values.endGroup()
        self.cached_values.sync()
        self.update_recent_lib_menu()

    def update_recent_lib_menu(self):
        """Updates the recent library menu from the latest values from the settings file."""
        # get recent libraries sorted by timestamp
        lib_items: list[Path] = []
        self.cached_values.beginGroup(AppCacheItems.LIBS_LIST)
        for key in sorted(self.cached_values.allKeys(), reverse=True):
            raw = self.cached_values.value(key, "", type=str)
            path = decode_library_path(raw, self.portable_root)
            if path is not None:
                lib_items.append(path)
        self.cached_values.endGroup()

        self.main_window.menu_bar.rebuild_open_recent_library_menu(
            lib_items,
            self.settings.show_filepath,  # TODO: once QtDriver is a Singleton remove this parameter
            self.open_recent_library,
            self.clear_recent_libs,
        )

    def clear_recent_libs(self):
        """Clear the list of recent libraries from the settings file."""
        cache = self.cached_values
        cache.beginGroup(AppCacheItems.LIBS_LIST)
        self.cached_values.remove("")
        self.cached_values.endGroup()
        self.cached_values.sync()
        self.update_recent_lib_menu()

    def apply_appearance(self, background_payload: bytes | None = None) -> None:
        settings = self.settings.appearance
        if self.theme_controller.classic_mode != self.settings.theme:
            self.theme_controller.apply(
                self.settings.interface_theme, settings, classic_mode=self.settings.theme
            )
        else:
            self.theme_controller.apply_typography(settings)
        self.main_window.setFont(self.app.font())
        self.main_window.setPalette(self.app.palette())
        self.apply_window_background(background_payload)
        self.main_window.thumb_layout.update_filename_font(settings.font_points)
        for preview in self.main_window.findChildren(StaticPreviewButton):
            preview.update()

    def apply_window_background(self, background_payload: bytes | None = None) -> None:
        settings = self.settings.appearance
        if not CUSTOM_BACKGROUND_ENABLED:
            self.main_window.set_window_background(QColor(), QPixmap(), settings=settings)
            return
        self.main_window.set_window_background(
            QColor(settings.background_color),
            read_background(settings, self.settings.loaded_from.parent, background_payload),
            settings=settings,
        )

    def _setup_theme_menu(self) -> None:
        menu = self.main_window.menu_bar.theme_menu
        group = QActionGroup(menu)
        group.setExclusive(True)
        for theme in InterfaceTheme:
            action = menu.addAction(Translations[f"theme.{theme.value}"])
            action.setCheckable(True)
            action.setData(str(theme))
            action.setChecked(theme == self.settings.interface_theme)
            group.addAction(action)
            action.triggered.connect(
                lambda _checked, theme=theme: self._switch_interface_theme(theme, group)
            )

    def _switch_interface_theme(self, theme: InterfaceTheme, group: QActionGroup) -> None:
        if theme == self.settings.interface_theme:
            return
        try:
            self.settings.model_copy(update={"interface_theme": theme}).save()
        except OSError:
            for action in group.actions():
                action.setChecked(action.data() == str(self.settings.interface_theme))
            QMessageBox.warning(
                self.main_window, self.base_title, Translations["appearance.save_error"]
            )
            return
        self.settings.interface_theme = theme
        for action in group.actions():
            action.setChecked(action.data() == str(theme))
        self.theme_controller.apply(theme, self.settings.appearance)
        self.apply_appearance()
        if self.lib.library_dir is not None:
            self.main_window.thumb_layout.refresh_preview_theme()
            self.main_window.preview_panel.refresh_interface_theme()

    def open_appearance_dialog(self) -> None:
        dialog = AppearanceDialog(
            self.main_window,
            self.settings,
            preview=self.apply_appearance,
            preview_background=self.apply_window_background,
        )
        dialog.exec()

    def open_file_icon_settings(self, parent: QWidget | None = None) -> None:
        from tagstudio.qt.controllers.file_icon_settings_dialog import FileIconSettingsDialog

        renderer = QtFileRenderer(self.lib, self.settings, self.file_icons)

        def preview(name: str, draft: FileIconSettings, pending: dict[str, bytes]) -> QPixmap:
            return renderer.fallback(
                Path(name),
                (52, 52),
                (parent or self.main_window).devicePixelRatioF(),
                draft,
                pending=pending,
                sample=True,
            ).pixmap

        current = self.file_icon_store.load()
        dialog = FileIconSettingsDialog(
            parent or self.main_window,
            self.file_icon_store,
            current,
            preview=preview,
            styles=FILE_ICON_STYLES,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.file_icon_settings = dialog.settings
            self.refresh_file_icons()

    def refresh_file_icons(self) -> None:
        if self.folders_modal is not None:
            self.folders_modal.refresh_interface_theme()
        if self.lib.library_dir is not None:
            self.main_window.thumb_layout.refresh_file_icons()
            self.main_window.preview_panel.set_selection(self.selected)

    def open_settings_modal(self):
        SettingsPanel.build_modal(self).show()

    def _record_program_version(self) -> bool:
        """Record the version of the program to the cache file.

        Returns:
            bool: True if the current version is newer than the previously recorded one.
                Will be False on first time runs of the program, and True if it's not the first run
                but there's no existing record of the last version used.
        """
        is_first_run = not self.cached_values.allKeys()  # No cache keys means this is a first run
        last_version_opened = self.cached_values.value(AppCacheItems.LAST_VERSION_OPENED)
        self.cached_values.setValue(AppCacheItems.LAST_VERSION_OPENED, FORK_VERSION)
        self.cached_values.sync()

        if is_first_run:
            return False
        if not last_version_opened or str(last_version_opened) == VERSION:
            return True
        try:
            return semver.Version.parse(
                str(last_version_opened), optional_minor_and_patch=True
            ) < semver.Version.parse(FORK_VERSION, optional_minor_and_patch=True)
        except ValueError:
            return str(last_version_opened) != FORK_VERSION

    def show_changelog(self):
        if not hasattr(self, "changelog_modal"):
            self.changelog_modal = Modal(
                ChangelogModal(),
                window_title=Translations["changelog.window_title"],
                inline_title=False,
            )
        self.changelog_modal.show()

    def _library_name(self, path: Path) -> str:
        record = self.library_registry.find_by_root(path)
        if record is not None:
            return record.name
        if self.settings.show_filepath == ShowFilepathOption.SHOW_FULL_PATHS:
            return str(path)
        return path.name or str(path)

    def open_library(
        self, path: Path, *, allow_creation: bool = True, management_dir: Path | None = None
    ) -> None:
        """Open a TagStudio library."""
        if management_dir is None and self.portable_root is not None:
            self.managed_libraries.open_resource(path, allow_new=allow_creation)
            return
        retry = partial(
            self.open_library, path, allow_creation=allow_creation, management_dir=management_dir
        )
        if self.cache_maintenance_active:
            self._after_cache_maintenance = retry
            return
        if self._defer_open_during_startup(retry):
            return
        library_dir_display = self._library_name(path)
        message = Translations.format("splash.opening_library", library_path=library_dir_display)
        self.main_window.landing_widget.set_status_label(message)
        self.main_window.status_bar.showMessage(message, 3)
        self.main_window.repaint()

        if self.lib.library_dir:
            self.close_library()

        self._begin_startup_library(
            path,
            show_changelog=False,
            startup=False,
            allow_creation=allow_creation,
            management_dir=management_dir,
        )

    def _show_library_migration(self, path: Path, reopen: Callable[[], object]) -> None:
        self.migration_modal = JsonMigrationModal(path)
        self.migration_modal.migration_finished.connect(reopen)
        self.main_window.landing_widget.set_status_label("")
        self.migration_modal.paged_panel.show()

    def _initial_browsing_state(self) -> BrowsingState:
        return self._default_browsing_state().with_show_hidden_entries(
            self.main_window.show_hidden_entries
        )

    def _init_library(
        self, path: Path, open_status: OpenLibraryResult, *, startup: PreparedLibrary
    ):
        assert self.lib.library_dir
        self._music_card_prompted = False
        self.management.open(startup.management)
        self.init_workers()
        self.__reset_navigation()

        self.sync_library_watcher(startup.watch)
        startup.watch = None

        record = self.library_registry.find_by_root(self.lib.library_dir)
        name = record.name if record is not None else self.lib.library_dir.name
        self.main_window.setWindowTitle(f'{self.base_title} "{name}"')
        self.main_window.menu_bar.rename_library_action.setEnabled(record is not None)

        self.set_select_actions_visibility()
        self.main_window.menu_bar.save_library_backup_action.setEnabled(True)
        self.main_window.menu_bar.close_library_action.setEnabled(True)
        self.main_window.menu_bar.refresh_dir_action.setEnabled(True)
        self.main_window.menu_bar.tag_manager_action.setEnabled(True)
        self.main_window.menu_bar.color_manager_action.setEnabled(True)
        self.main_window.menu_bar.field_template_manager_action.setEnabled(True)
        self.main_window.menu_bar.ignore_modal_action.setEnabled(True)
        self.main_window.menu_bar.new_tag_action.setEnabled(True)
        self.main_window.menu_bar.fix_unlinked_entries_action.setEnabled(True)
        self.main_window.menu_bar.fix_dupe_files_action.setEnabled(True)
        self.main_window.menu_bar.folders_to_tags_action.setEnabled(True)
        self.main_window.menu_bar.library_info_action.setEnabled(True)

        self.main_window.preview_panel.set_selection(self.selected)

        self.main_window.set_sorting(startup.state.sorting_mode, ascending=startup.state.ascending)
        self.update_browsing_state(startup.state, page=startup.page)
        self.main_window.toggle_landing_page(enabled=False)

        self.update_libs_list(path)
        self.cached_values.setValue(
            AppCacheItems.LAST_LIBRARY, self._stored_library_path(self.lib.library_dir)
        )
        if record is not None:
            self.cached_values.setValue("library/last-id", record.id)
        else:
            self.cached_values.remove("library/last-id")
        self.cached_values.sync()
        self.management.files_added(startup.new_files, startup=True)
        self._schedule_music_card_prompt()
        if startup.reconcile_on_open:
            self.add_new_files_callback(startup_scan=True)
        self.connections.opened()
        return open_status

    def drop_event(self, event: QDropEvent):
        if event.source() is self:
            return

        if not event.mimeData().hasUrls():
            return

        urls = event.mimeData().urls()
        logger.info("New items dragged in", urls=urls)
        drop_import = DropImportModal(self)
        drop_import.import_urls(urls)

    def drag_enter_event(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.accept()
        else:
            event.ignore()

    def drag_move_event(self, event: QDragMoveEvent):
        if event.mimeData().hasUrls():
            event.accept()
        else:
            event.ignore()

    def _all_result_ids(self) -> list[int]:
        if self.pages_count <= 1 or not self.lib.library_dir:
            return self.frame_content
        return self.lib.search_library(
            self.browsing_history.current,
            None,
            filters=self.management.filters,
            rules=self.management.rules,
        ).ids

    def select_all(self):
        self._selected = OrderedDict.fromkeys(self._all_result_ids())
        self.main_window.thumb_layout.update_selected()

    def select_inverse(self):
        selected = OrderedDict()
        for id in self._all_result_ids():
            if id not in self._selected:
                selected[id] = None

        self._selected = selected
        self.main_window.thumb_layout.update_selected()

    def select_entry(self, entry_id: int):
        if entry_id in self._selected:
            self._selected.pop(entry_id)
        else:
            self._selected[entry_id] = None
        self.main_window.thumb_layout.update_selected()

    def select_to_entry(self, entry_id: int):
        if len(self._selected) == 0:
            self.select_entry(entry_id)
            return
        last_selected = reversed(self._selected).__next__()
        if last_selected not in self.frame_content or entry_id not in self.frame_content:
            self.select_entry(entry_id)
            return
        start = self.frame_content.index(last_selected)
        end = self.frame_content.index(entry_id)

        if start > end:
            end, start = start, end
        else:
            end += 1

        for i in range(start, end):
            entry_id = self.frame_content[i]
            self._selected[entry_id] = None
        self.main_window.thumb_layout.update_selected()

    def clear_selected(self):
        self._selected.clear()
        self.main_window.thumb_layout.update_selected()

    def log_optional_modules(self) -> None:
        """Logs the status of optional modules."""
        status_classes: list[tuple[str, type[ModuleStatus]]] = [
            ("FFmpeg", FfmpegStatus),
            ("FFprobe", FfprobeStatus),
            ("ripgrep", RipgrepStatus),
        ]

        for name, sc in status_classes:
            if sc.which():
                logger.info(f"[QtDriver] {name} found", which=sc.which(), version=sc.version())
            else:
                logger.warning(f"[QtDriver] {name} not found")
