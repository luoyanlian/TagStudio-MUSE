# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import os
import stat
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterator
from datetime import datetime
from itertools import islice
from pathlib import Path
from threading import Lock, Thread
from typing import TYPE_CHECKING

import structlog
from PySide6.QtCore import QObject, Qt, QTimer, Slot
from PySide6.QtWidgets import QApplication
from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.library.alchemy.constants import SQL_FILENAME
from tagstudio.core.library.ignore import build_ignore_matcher
from tagstudio.core.library.paths import (
    directory_identity,
    indexed_path_stat,
    internal_path_checker,
    walk_library_files,
)
from tagstudio.core.library.watch_events import ChangeAction, FileChange, WindowsDirectoryWatcher
from tagstudio.core.utils.types import unwrap
from tagstudio.i18n.translations import Translations

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)
SETTLE_SECONDS = 0.65
BATCH_SIZE = 256
PENDING_LIMIT = 32768
NOTICE_BATCH_LIMIT = 128
DEPARTURES = {ChangeAction.REMOVED, ChangeAction.RENAMED_OLD_NAME}
ARRIVALS = {ChangeAction.ADDED, ChangeAction.RENAMED_NEW_NAME}


def _paired_moves(events: list[FileChange]) -> Iterator[tuple[FileChange, FileChange]]:
    """Pair a unique origin and destination for the same native file identity."""
    groups: dict[tuple[int, bool | None, int | None], list[FileChange]] = defaultdict(list)
    for event in events:
        if event.file_id and event.action != ChangeAction.MODIFIED:
            groups[(event.file_id, event.is_directory, event.birthtime_ns)].append(event)
    for group in groups.values():
        old = {e.path.as_posix(): e for e in group if e.action in DEPARTURES}
        new = {e.path.as_posix(): e for e in group if e.action in ARRIVALS}
        origins, destinations = old.keys() - new.keys(), new.keys() - old.keys()
        if len(origins) == len(destinations) == 1:
            yield old[origins.pop()], new[destinations.pop()]


class LibraryWatch:
    """Buffer native notifications before the UI is ready to update the index."""

    def __init__(self, root: Path, *, management_dir: Path | None = None) -> None:
        self._is_internal = internal_path_checker(root, management_dir)
        self._notices: deque[list[FileChange]] = deque()
        self._lock = Lock()
        self._gap = False
        self.backend = WindowsDirectoryWatcher(root, self._receive, lambda: self._put(None))

    def _receive(self, changes: list[FileChange]) -> None:
        files = [change for change in changes if not self._is_internal(change.path)]
        if files:
            self._put(files)

    def _put(self, changes: list[FileChange] | None) -> None:
        with self._lock:
            if changes is None or len(self._notices) >= NOTICE_BATCH_LIMIT:
                # A rename must never pair an old notification with one across a gap.
                self._notices.clear()
                self._gap = True
            if changes is not None:
                self._notices.append(changes)

    def take(self, limit: int) -> tuple[bool, list[list[FileChange]]]:
        """Read the gap flag and the following batches as one snapshot."""
        with self._lock:
            gap, self._gap = self._gap, False
            return gap, [self._notices.popleft() for _ in range(min(limit, len(self._notices)))]

    def close(self) -> None:
        self.backend.close()


class LiveLibraryIndex(QObject):
    """Reduce native notifications and serialize library updates on the UI thread."""

    def __init__(
        self,
        driver: QtDriver,
        on_added: Callable[[int], None] | None = None,
        *,
        watch: LibraryWatch | None = None,
    ) -> None:
        super().__init__(driver)
        self.driver = driver
        self._on_added = on_added
        self._background_paths: set[Path] = set()
        self.root = unwrap(driver.lib.library_dir).resolve()
        self.management_dir = unwrap(driver.lib.management_dir)
        self._is_internal = internal_path_checker(self.root, self.management_dir)
        self.engine = driver.lib.engine
        self._identity = self._root_identity(driver.lib.resource_root_identity)
        self._active = True
        self.pause_writes = False
        self._recover = False
        self._reconciling = False
        self._offline = False
        self._events: list[FileChange] = []
        self._first_event_at = 0.0
        self._last_event_at = 0.0
        self._walks: deque[Iterator[Path]] = deque()
        self._pending: OrderedDict[Path, tuple[tuple[int, int, int, int], float] | None] = (
            OrderedDict()
        )
        self._watch = watch or LibraryWatch(self.root, management_dir=self.management_dir)
        self._backend = self._watch.backend

        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._backend.start()
        self._timer.start()

    def _root_identity(
        self, known_root: tuple[int, int] | None = None
    ) -> tuple[int, int, int, int] | None:
        try:
            root = known_root or directory_identity(self.root)
            database = (self.management_dir / SQL_FILENAME).stat()
            return *root, database.st_dev, database.st_ino
        except OSError:
            return None

    def close(self, *, wait: bool = True) -> Thread | None:
        self._active = False
        self._timer.stop()
        worker = self._backend.close(wait=wait)
        # Avoid nested QObject teardown when the deferred child deletion releases the driver.
        self.setParent(None)
        self.deleteLater()
        return worker

    def _receive(self, events: list[FileChange]) -> None:
        if not self._active:
            return
        incoming = [event for event in events if not self._is_internal(event.path)]
        if not incoming:
            return
        if len(self._events) + len(incoming) > PENDING_LIMIT:
            self._on_gap()
            return
        now = time.monotonic()
        if not self._events:
            self._first_event_at = now
        if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
            self._background_paths.update(event.path for event in incoming)
        self._events.extend(incoming)
        self._last_event_at = now

    def _on_gap(self) -> None:
        if self._active:
            self._background_paths.clear()
            self._events.clear()
            self._pending.clear()
            self._walks.clear()
            self._recover = True

    def _path_stat(self, path: Path) -> tuple[Path, os.stat_result] | None:
        if self._is_internal(path):
            return None
        return indexed_path_stat(self.root, path)

    def _apply_events(self) -> bool:
        events, self._events = self._events, []
        changed = False
        for old, new in _paired_moves(events):
            destination = self._path_stat(new.path)
            if destination is None:
                continue
            path, current = destination
            if current.st_ino != new.file_id or (
                new.birthtime_ns is not None and new.birthtime_ns != current.st_birthtime_ns
            ):
                continue
            # A moved directory may contain a recreated child. Its arrivals are
            # enumerated below and each child's own identity decides the relink.
            if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
                continue
            allow_unknown_identity = True
            if old.path != new.path:
                try:
                    source_path = self.root / old.path
                    if source_path.parent.resolve(strict=True) != source_path.parent:
                        continue
                    source = source_path.lstat()
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                else:
                    if os.path.samestat(source, current):
                        continue
                    allow_unknown_identity = False
            changed |= self.driver.lib.relink_watched_path(
                old.path,
                path,
                is_directory=False,
                require_matching_identity_from=current,
                allow_unknown_identity=allow_unknown_identity,
            )
        for event in events:
            if event.action in DEPARTURES:
                self._pending.pop(event.path, None)
                changed = True
                continue
            observed = self._path_stat(event.path)
            if observed is None:
                continue
            path, data = observed
            if stat.S_ISDIR(data.st_mode):
                if event.action in ARRIVALS:
                    self._walks.append(walk_library_files(self.root, self._is_internal, start=path))
            elif stat.S_ISREG(data.st_mode):
                self._pending[path] = None
                if len(self._pending) > PENDING_LIMIT:
                    self._on_gap()
                    return changed
        departed = {event.path for event in events if event.action in DEPARTURES}
        if departed and (connections := getattr(self.driver, "connections", None)):
            connections.check(departed)
        return changed

    def _drain_notifications(self) -> None:
        gap, batches = self._watch.take(32)
        if gap:
            self._on_gap()
        for changes in batches:
            self._receive(changes)

    def flush_moves_before_manual_save(self) -> None:
        self._drain_notifications()
        if (
            self._active
            and self._events
            and self._identity is not None
            and self._root_identity() == self._identity
            and self._apply_events()
        ):
            self._update_view()

    def _settled_files(
        self, now: float
    ) -> tuple[dict[Path, tuple[datetime, bool]], dict[Path, os.stat_result]]:
        settled: dict[Path, tuple[datetime, bool]] = {}
        observations: dict[Path, os.stat_result] = {}
        ignore = build_ignore_matcher(
            self.root, management_dir=self.management_dir, paths_checked=True
        )
        for _ in range(min(BATCH_SIZE, len(self._pending))):
            path, previous = self._pending.popitem(last=False)
            if previous and now < previous[1]:
                self._pending[path] = previous
                continue
            observed = self._path_stat(path)
            if observed is None:
                continue
            # The path may have changed case while the file was pending.
            path, data = observed
            if not stat.S_ISREG(data.st_mode):
                continue
            signature = (data.st_mtime_ns, data.st_size, data.st_dev, data.st_ino)
            if previous is None or signature != previous[0]:
                self._pending[path] = (signature, now + SETTLE_SECONDS)
            else:
                settled[path] = datetime.fromtimestamp(data.st_mtime), not ignore(path)
                observations[path] = data
        return settled, observations

    def _update_view(self) -> None:
        self.driver.update_browsing_state()
        self.driver.main_window.preview_panel.set_selection(self.driver.selected)

    @Slot()
    def _tick(self) -> None:
        if not self._active or self.pause_writes or self.engine is not self.driver.lib.engine:
            return
        self._drain_notifications()
        identity = self._root_identity()
        if self._identity is None or identity != self._identity:
            if not self._offline:
                self.driver.main_window.status_bar.showMessage(Translations["watch.offline"])
                self._offline = True
            self._on_gap()
            return
        if self._recover:
            if self.driver._manual_scan_token is None:
                self._recover = False
                self._offline = False
                self._reconciling = True
                self.driver.add_new_files_callback(show_progress=False)
            return
        if self._reconciling:
            if self.driver._manual_scan_token is not None:
                return
            self._reconciling = False
        if not (self._events or self._walks or self._pending):
            return

        now = time.monotonic()
        changed = False
        try:
            if self._events and (
                now - self._last_event_at > 0.25 or now - self._first_event_at > 1.0
            ):
                changed |= self._apply_events()
            if self._walks and len(self._pending) <= BATCH_SIZE * 2:
                paths = list(islice(self._walks[0], BATCH_SIZE))
                if not paths:
                    self._walks.popleft()
                for path in paths:
                    self._pending.setdefault(path, None)
            if self._pending:
                added_ids: list[int] = []
                files, observations = self._settled_files(now)
                changed |= self.driver.lib.update_watched_files(
                    files, added_ids=added_ids, observations=observations
                )
                if files and (connections := getattr(self.driver, "connections", None)):
                    connections.check(set(files))
                background = not self._background_paths.isdisjoint(files)
                self._background_paths.difference_update(files)
                if self._on_added is not None and added_ids:
                    if background and self._on_added == self.driver._record_files_added:
                        self.driver._record_files_added(len(added_ids), background=True)
                    else:
                        self._on_added(len(added_ids))
                elif (
                    changed
                    and getattr(self.driver, "_management", None)
                    and self.driver.management._notice is not None
                ):
                    self.driver.management.files_added(0)
            if not (self._events or self._walks or self._pending):
                self._background_paths.clear()
        except (OSError, SQLAlchemyError) as error:
            logger.warning("Could not update watched library", root=self.root, error=error)
            self._on_gap()
            return
        if changed:
            self._update_view()
