# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread

import structlog
from PySide6.QtCore import QObject, QTimer, Signal

from tagstudio.core.library.alchemy.enums import BrowsingState
from tagstudio.core.library.alchemy.library import Library, OpenLibraryResult
from tagstudio.core.library.management import FileRules, ManagementFilters, load_management
from tagstudio.core.library.refresh import RefreshTracker
from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import AppSettings, SearchPageSize
from tagstudio.qt.cache_manager import CacheManager
from tagstudio.qt.controllers.library_browsing import BrowsingPage, query_browsing_page
from tagstudio.qt.controllers.live_library_index import LibraryWatch
from tagstudio.qt.controllers.loading_progress import LoadingProgress, LoadingStep

logger = structlog.get_logger(__name__)


@dataclass
class PreparedLibrary:
    """State that can be adopted after the worker closes its SQLite connections."""

    library: Library
    cache_manager: CacheManager
    management: tuple[FileRules, ManagementFilters]
    new_files: int
    state: BrowsingState
    page: BrowsingPage
    watch: LibraryWatch | None = None
    reconcile_on_open: bool = False


@dataclass
class StartupLibraryResult:
    status: OpenLibraryResult
    prepared: PreparedLibrary | None = None


def _prepare_library(
    path: Path,
    scan_files: bool,
    cache_size: float,
    cache_quality: int,
    state: BrowsingState,
    page_size: SearchPageSize,
    cancelled: Event,
    messages: Queue[LoadingStep | StartupLibraryResult],
    allow_creation: bool,
    watch: LibraryWatch | None,
    management_dir: Path | None,
) -> None:
    """Do filesystem and database work without accessing Qt widgets or live driver state."""
    library = Library()
    result = StartupLibraryResult(OpenLibraryResult(success=False, library_path=path))
    try:
        if cancelled.is_set():
            return
        path = path.expanduser()
        result.status = library.open_library(
            path, allow_creation=allow_creation, management_dir=management_dir
        )
        if not result.status.success or cancelled.is_set():
            return

        management = load_management(path, management_dir=library.management_dir)
        from tagstudio.core.library.alchemy.collections_new import batches, finish_initial

        if management[1].batch_id and not any(
            item.key == management[1].batch_id for item in batches(library.engine)
        ):
            management = (management[0], replace(management[1], batch_id=None, new_only=False))
        library.management_rules = management[0]
        cache = CacheManager(
            path,
            max_size=cache_size,
            img_quality=cache_quality,
            management_dir=library.management_dir,
        )
        if cancelled.is_set():
            return
        added_ids: list[int] = []
        # A populated database can show a real page while the filesystem is checked. Empty
        # databases still need an initial scan to produce their first meaningful results.
        reconcile_on_open = scan_files and library.entries_count > 0
        if scan_files and watch is not None:
            try:
                watch.backend.start()
            except OSError:
                logger.exception("Could not start native file observation before scanning")
        if scan_files and not reconcile_on_open:
            messages.put(LoadingStep(Translations["library.refresh.title"]))
            tracker = RefreshTracker(library)
            for count in tracker.refresh_dir(path):
                if cancelled.is_set():
                    return
                messages.put(
                    LoadingStep(
                        Translations.format(
                            "library.refresh.scanning.plural",
                            searched_count=f"{count:n}",
                            found_count=f"{tracker.files_count:n}",
                        )
                    )
                )
            total = len(tracker.tracked_files) + tracker.files_count
            for count in tracker.save_new_files(added_ids):
                if cancelled.is_set():
                    return
                messages.put(indexing_step(count, total))
        if cancelled.is_set():
            return
        if library.engine is not None:
            finish_initial(library.engine)
        messages.put(LoadingStep(Translations["status.library_search_query"]))
        page = query_browsing_page(library, state, page_size, *management)
        if not cancelled.is_set():
            result.prepared = PreparedLibrary(
                library,
                cache,
                management,
                len(added_ids),
                state,
                page,
                reconcile_on_open=reconcile_on_open,
            )
    except (FileNotFoundError, ValueError) as error:
        # Missing roots and invalid settings need to retain their distinct diagnostics.
        missing = isinstance(error, FileNotFoundError) or not path.is_dir()
        result.status = OpenLibraryResult(
            success=False,
            library_path=path,
            error_title=Translations["menu.file.missing_library.title"] if missing else None,
            error_description=None if missing else f"{type(error).__name__}: {error}",
        )
    except Exception as error:
        logger.exception("Startup library load failed", path=path)
        result.status = OpenLibraryResult(
            success=False,
            library_path=path,
            error_description=f"{type(error).__name__}: {error}",
        )
    finally:
        if result.prepared is None:
            library.close()
        messages.put(result)


def indexing_step(count: int, total: int) -> LoadingStep:
    return LoadingStep(
        Translations.format("library.loading.indexing", count=f"{count:n}", total=f"{total:n}"),
        count,
        total,
    )


class StartupLibraryLoad(QObject):
    """Prepare a library in the background and report stages to the main window."""

    finished = Signal(object)

    def __init__(
        self,
        progress: LoadingProgress,
        path: Path,
        message: str,
        settings: AppSettings,
        state: BrowsingState,
        *,
        allow_creation: bool,
        watch_before_scan: bool,
        management_dir: Path | None = None,
    ) -> None:
        super().__init__(progress)
        self._progress = progress
        self._message = message
        self._watch = (
            LibraryWatch(path.expanduser(), management_dir=management_dir)
            if watch_before_scan
            else None
        )
        self._messages: Queue[LoadingStep | StartupLibraryResult] = Queue()
        self._cancelled = Event()
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._poll)
        self._thread = Thread(
            target=_prepare_library,
            args=(
                path,
                settings.scan_files_on_open,
                settings.thumb_cache_size,
                settings.cached_thumb_quality,
                state,
                settings.search_page_size,
                self._cancelled,
                self._messages,
                allow_creation,
                self._watch,
                management_dir,
            ),
            # Let migrations and backup copies reach a safe stopping point on process exit.
            daemon=False,
            name="TagStudio prepare library",
        )

    def start(self) -> None:
        self._progress.begin(self, LoadingStep(self._message))
        self._timer.start()
        self._thread.start()

    def cancel(self) -> None:
        """Ask the worker to stop at its next safe point."""
        self._cancelled.set()

    def dismiss(self) -> None:
        self.cancel()
        self._timer.stop()
        self._progress.finish(self)
        if self._watch is not None:
            self._watch.close()
            self._watch = None
        self.deleteLater()

    def _poll(self) -> None:
        while True:
            try:
                update = self._messages.get_nowait()
            except Empty:
                return
            if isinstance(update, StartupLibraryResult):
                self._timer.stop()
                if update.prepared is not None and not self._cancelled.is_set():
                    update.prepared.watch, self._watch = self._watch, None
                self.finished.emit(update)
                return
            self._progress.report(self, update)
