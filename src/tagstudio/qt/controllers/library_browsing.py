# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import math
from collections.abc import Callable
from contextlib import suppress
from copy import copy
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Thread
from time import monotonic

import structlog
from PySide6.QtCore import QObject, Qt, Signal

from tagstudio.core.library.alchemy.enums import BrowsingState
from tagstudio.core.library.alchemy.library import Library, SearchResult
from tagstudio.core.library.management import FileRules, ManagementFilters
from tagstudio.qt.app_settings import SearchPageSize

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BrowsingPage:
    results: SearchResult
    total_pages: int
    management_counts: tuple[int, int, int]
    new_results: int
    duration: float


def query_browsing_page(
    library: Library,
    state: BrowsingState,
    page_size: SearchPageSize,
    rules: FileRules,
    filters: ManagementFilters,
) -> BrowsingPage:
    """Fetch a page and its filter counts without accessing widgets."""
    start = monotonic()
    limit = None if page_size == "unlimited" else page_size
    state.page_index = max(0, state.page_index) if limit else 0
    results = library.search_library(state, limit, filters=filters, rules=rules)
    total_pages = math.ceil(results.total_count / limit) if limit else int(bool(results))
    last_page = max(0, total_pages - 1)
    if state.page_index > last_page:
        state.page_index = last_page
        results = library.search_library(state, limit, filters=filters, rules=rules)

    counts = library.management_counts()
    new_results = 0
    if filters.new_only:
        new_results = results.total_count
    elif counts[2]:
        new_results = library.search_library(
            state.with_page_index(0),
            None,
            filters=replace(filters, new_only=True),
            rules=rules,
            probe=True,
        ).total_count
    return BrowsingPage(results, total_pages, counts, new_results, monotonic() - start)


@dataclass(frozen=True)
class _PageRequest:
    library: Library
    state: BrowsingState
    page_size: SearchPageSize
    rules: FileRules
    filters: ManagementFilters
    deliver: Callable[[BrowsingPage | None, int], None]


class BackgroundBrowsing(QObject):
    """Run one file-backed query at a time and keep the most recent pending request."""

    _completed = Signal(object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._pending: _PageRequest | None = None
        self._latest: _PageRequest | None = None
        self._worker: Thread | None = None
        self._worker_root: Path | None = None
        self._completed.connect(self._publish, Qt.ConnectionType.QueuedConnection)

    def submit(
        self,
        library: Library,
        state: BrowsingState,
        page_size: SearchPageSize,
        rules: FileRules,
        filters: ManagementFilters,
        deliver: Callable[[BrowsingPage | None, int], None],
    ) -> None:
        # Closing or replacing the driver's live Library cannot change the worker's state.
        snapshot = replace(state, page_positions={})
        self._pending = self._latest = _PageRequest(
            copy(library), snapshot, page_size, rules, filters, deliver
        )
        self._start()

    def cancel(self) -> None:
        self._pending = self._latest = None

    def worker_for(self, root: Path | None) -> Thread | None:
        if root is None or root == self._worker_root:
            return self._worker
        return None

    def _start(self) -> None:
        request = self._pending
        if request is None or self._worker is not None:
            return
        self._pending = None
        self._worker_root = request.library.library_dir
        self._worker = Thread(
            target=self._read, args=(request,), name="MUSE result query"
        )
        self._worker.start()

    def _read(self, request: _PageRequest) -> None:
        page = None
        try:
            page = query_browsing_page(
                request.library, request.state, request.page_size,
                request.rules, request.filters,
            )
        except Exception:
            logger.exception("Background result query failed")
        with suppress(RuntimeError):
            self._completed.emit(request, page)

    def _publish(self, request: _PageRequest, page: BrowsingPage | None) -> None:
        self._worker = None
        self._worker_root = None
        if request is self._latest:
            self._latest = None
            request.deliver(page, request.state.page_index)
        self._start()
